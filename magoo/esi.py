"""ESI integration: EVE SSO OAuth2, token storage/refresh, endpoint fetchers,
and Snapshot assembly (PROJECT.md §8).

Authenticates as a PUBLIC client using PKCE, with the application's client id
shipped in config.ESI_CLIENT_ID. No client secret is sent or stored: CCP
documents the client id as public, and PKCE exists precisely so a distributed
app can ship without a secret — one embedded in a binary would not be secret
anyway. The web UI drives login (web.sso_login), which sends the user to
their own browser per RFC 8252.

Tokens live in the esi_token table. The plan is advisory; ESI is the ledger.

CLI:
    python -m magoo.esi status       # authed characters + token health
    python -m magoo.esi test         # pull assets/jobs for the pool
"""

import base64
import contextlib
import contextvars
import hashlib
import os
import secrets
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import httpx
import jwt
from jwt import PyJWKClient

from . import config, store

SSO_AUTHORIZE_URL = "https://login.eveonline.com/v2/oauth/authorize"
SSO_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"
SSO_JWKS_URL = "https://login.eveonline.com/oauth/jwks"
ESI_BASE = "https://esi.evetech.net/latest"

USER_AGENT = config.USER_AGENT


def _int_header(headers, name: str, default: int) -> int:
    """Defensive integer header parse: Retry-After may legally be an
    HTTP-date (RFC 9110), and a fronting proxy can send junk — either used
    to crash esi_request with ValueError mid-refresh."""
    try:
        return int(headers.get(name, default) or default)
    except (TypeError, ValueError):
        return default


def esi_request(
    url: str,
    params: dict | None = None,
    headers: dict | None = None,
    client: httpx.Client | None = None,
    retry_429: bool = True,
) -> httpx.Response:
    """All ESI traffic funnels through here for CCP-guideline compliance:
    descriptive User-Agent, error-limit awareness (back off before the 420
    window trips, honor Retry-After when it does), and retry on transient
    5xx. retry_429=False hands a 429 straight back: the v1.27.0 Ledger's
    endpoints sit in 15-minute rate groups, where a minute's sleep cannot
    help and the caller stops the whole group instead."""
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        merged.update(headers)
    resp = None
    for attempt in range(4):
        if client is not None:
            resp = client.get(url, params=params or {}, headers=merged)
        else:
            resp = httpx.get(
                url, params=params or {}, headers=merged, timeout=60.0
            )
        remain = _int_header(resp.headers, "X-ESI-Error-Limit-Remain", 100)
        reset = _int_header(resp.headers, "X-ESI-Error-Limit-Reset", 1)
        if resp.status_code == 429 and not retry_429:
            return resp
        if resp.status_code in (420, 429):
            wait = _int_header(resp.headers, "Retry-After", reset)
            time.sleep(min(wait + 1, 65))
            continue
        if remain <= 5:
            time.sleep(min(reset + 1, 65))  # nearly error-limited: cool off
        if resp.status_code in (502, 503, 504) and attempt < 3:
            time.sleep(2 * (attempt + 1))
            continue
        return resp
    return resp

# Derived, never a second literal: EVE SSO exact-matches the callback
# registered at developers.eveonline.com against what we send, so these
# must agree with the port the app actually binds.
CALLBACK_PORT = config.DEFAULT_PORT
CALLBACK_PATH = config.CALLBACK_PATH

# 2026-08-20: dropped esi-skills.read_skills.v1 and both read_blueprints
# scopes — skill levels and blueprint ME/TE are user-entered (v1.1 design);
# no code path ever read them from ESI. Existing tokens keep the old scope
# string until re-auth, which is harmless.
REQUESTED_SCOPES = (
    "esi-assets.read_assets.v1",
    "esi-industry.read_character_jobs.v1",
    "esi-assets.read_corporation_assets.v1",
    "esi-industry.read_corporation_jobs.v1",
    "esi-wallet.read_character_wallet.v1",
    "esi-wallet.read_corporation_wallets.v1",
    "esi-universe.read_structures.v1",  # resolve structures -> solar systems
    # v1.6: capital hulls sell-priced from a structure market (C-J6MT
    # Keepstar or custom). Must also be enabled on the app registration at
    # developers.eveonline.com; characters need a re-auth to pick it up.
    "esi-markets.structure_markets.v1",
    # v1.27.0 Ledger: the owner's own sell orders and issued contracts.
    # Wallet transactions ride on the two wallet scopes above. All four
    # must be enabled on the app registration BEFORE a character re-logs
    # (SSO answers invalid_scope otherwise); every existing token needs
    # that re-login — the ESI tab badges the ones still lacking them.
    "esi-markets.read_character_orders.v1",
    "esi-markets.read_corporation_orders.v1",
    "esi-contracts.read_character_contracts.v1",
    "esi-contracts.read_corporation_contracts.v1",
)

STRUCTURE_MARKETS_SCOPE = "esi-markets.structure_markets.v1"

# Ledger feed families per owner kind -> the scope a pulling token needs.
LEDGER_SCOPES = {
    ("character", "orders"): "esi-markets.read_character_orders.v1",
    ("corporation", "orders"): "esi-markets.read_corporation_orders.v1",
    ("character", "transactions"): "esi-wallet.read_character_wallet.v1",
    ("corporation", "transactions"): "esi-wallet.read_corporation_wallets.v1",
    ("character", "contracts"): "esi-contracts.read_character_contracts.v1",
    ("corporation", "contracts"): "esi-contracts.read_corporation_contracts.v1",
}


def missing_scopes(scopes_text: str | None) -> tuple[str, ...]:
    """REQUESTED_SCOPES a stored token does not carry, in request order —
    the ESI tab's "re-login needed" badge. _store_tokens records the JWT's
    scp claim on every login AND refresh, and a refresh never widens it,
    so only a fresh login can clear this."""
    held = set((scopes_text or "").split())
    return tuple(scope for scope in REQUESTED_SCOPES if scope not in held)

# ESI industry jobs use activity 9 for reactions in some eras and 11 in
# others; accept both and map onto the blueprint activity id.
_REACTION_JOB_ACTIVITIES = {9, 11}
# v1.23: copying (5) and invention (8) jobs credit their output blueprint
# into in-progress stock for the Invention tab's netting. They still
# contend for NO slot pool (decision "T2 invention chain" stands) and
# research (3/4) stays dropped entirely.
_LAB_JOB_ACTIVITIES = {config.ACTIVITY_COPYING, config.ACTIVITY_INVENTION}
_ACTIVE_JOB_STATUSES = {"active", "paused", "ready"}
# v1.29 revision 7 (user ruling 2026-09-29, contract amendment 4): the job
# feeds ask ESI for completed jobs too (include_completed — the last 90
# days), because a final job of the current buying cycle that finished and
# was DELIVERED before Mark executed still belongs to this cycle's wave.
# Such a job records its start in job_starts only — its output is on hand,
# so it never credits in_progress, the active-job counts or job_ends.
# cancelled / reverted jobs credit nothing in the snapshot maps
# (job_starts, in_progress, active_jobs, job_ends) but are still upserted
# into the durable industry_job record with their status (schema 13), so a
# job one update saw active stops counting as installed once ESI reports
# it cancelled — refresh_state's add_jobs keeps them past the status gate.
_DELIVERED_JOB_STATUS = "delivered"
_JOB_FEED_PARAMS = {"include_completed": "true"}

# v1.9: asset location flags that mean "fitted to / loaded in a ship or
# structure" (module, rig, subsystem, service, fuel, core, drone and
# fighter slots/bays) rather than "sitting in a hangar". Unless the user
# opts in (settings.count_fitted_stock), these — and anything deployed in
# space (an is_singleton asset whose own location is a solar system:
# anchored Upwell structures, sov hubs, POCOs, starbases, depots) — are left
# out of on-hand stock. Items STORED inside an excluded structure (corp
# hangar divisions) still count: the exclusion is per asset, never per
# subtree.
_FITTED_FLAG_PREFIXES = (
    "RigSlot",
    "HiSlot",
    "MedSlot",
    "LoSlot",
    "SubSystemSlot",
    "ServiceSlot",
    "FighterTube",
    "StructureActive",
    "StructureInactive",
    "StructureOffline",
)
_FITTED_FLAGS = frozenset({"StructureFuel", "QuantumCoreRoom", "DroneBay", "FighterBay"})


def _fitted_or_deployed(asset: dict, ref) -> bool:
    flag = asset.get("location_flag") or ""
    if flag in _FITTED_FLAGS or flag.startswith(_FITTED_FLAG_PREFIXES):
        return True
    if not asset.get("is_singleton"):
        return False
    if asset.get("location_type") == "solar_system":
        return True  # assembled and sitting in space = deployed
    if ref is not None:
        try:
            category = ref.type_info(asset["type_id"]).category_id
        except KeyError:
            return False
        return category == config.CATEGORY_STRUCTURE
    return False


# ---------------------------------------------------------------------------
# Credentials and tokens
# ---------------------------------------------------------------------------


def client_id() -> str:
    """The application's PUBLIC client ID (config.ESI_CLIENT_ID).

    Magoo ships one registered EVE application and authenticates as a public
    client using PKCE — CCP's documented shape for native apps. There is no
    client secret in this code path at all: one embedded in a distributed
    binary would not be secret, and keeping a confidential branch alive
    would mean the developer's machine ran different code from every
    player's, so the shipped flow would never actually be under test.

    MAGOO_ESI_CLIENT_ID overrides it for development against a separate
    registration.
    """
    return os.environ.get("MAGOO_ESI_CLIENT_ID") or config.ESI_CLIENT_ID


def _token_request(form: dict) -> dict:
    """Public-client token request: client_id travels in the form body and
    no Authorization header is sent. Both the authorization-code exchange
    and the refresh grant come through here."""
    form["client_id"] = client_id()
    resp = httpx.post(
        SSO_TOKEN_URL,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _decode_token(access_token: str) -> dict:
    """Validate the JWT against EVE SSO's JWKS and return its claims."""
    signing_key = PyJWKClient(SSO_JWKS_URL).get_signing_key_from_jwt(
        access_token
    )
    return jwt.decode(
        access_token,
        signing_key.key,
        algorithms=["RS256", "ES256"],
        audience="EVE Online",
        options={"verify_iss": False},  # issuer varies: host vs https URL
        leeway=120,  # tolerate local clock skew vs SSO's iat/exp
    )


def _store_tokens(conn, tokens: dict) -> tuple[int, str]:
    claims = _decode_token(tokens["access_token"])
    character_id = int(claims["sub"].split(":")[-1])
    character_name = claims.get("name", f"character {character_id}")
    expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=tokens.get("expires_in", 1199)
    )
    conn.execute(
        "INSERT INTO esi_token (character_id, refresh_token, access_token, "
        "expires_at, scopes) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (character_id) DO UPDATE SET refresh_token = "
        "excluded.refresh_token, access_token = excluded.access_token, "
        "expires_at = excluded.expires_at, scopes = excluded.scopes",
        (
            character_id,
            tokens["refresh_token"],
            tokens["access_token"],
            expires_at.isoformat(),
            " ".join(claims.get("scp", []))
            if isinstance(claims.get("scp"), list)
            else claims.get("scp", ""),
        ),
    )
    # Every count flag starts off. Written explicitly rather than left to the
    # column defaults: SQLite cannot alter a default, so a database created
    # before this change still declares DEFAULT 1 and would otherwise opt the
    # character in behind the user's back. count_assets already defaults to 0
    # and is omitted so this still works if its migration has not run.
    conn.execute(
        "INSERT OR IGNORE INTO pool_character "
        "(character_id, character_name, include_assets, include_job_slots) "
        "VALUES (?, ?, 0, 0)",
        (character_id, character_name),
    )
    conn.commit()
    return character_id, character_name


def access_token(conn, character_id: int) -> str:
    """Current access token, refreshing transparently when stale."""
    row = conn.execute(
        "SELECT * FROM esi_token WHERE character_id = ?", (character_id,)
    ).fetchone()
    if row is None:
        raise RuntimeError(f"character {character_id} is not authenticated")
    if row["expires_at"]:
        expires = datetime.fromisoformat(row["expires_at"])
        if expires > datetime.now(timezone.utc) + timedelta(seconds=60):
            return row["access_token"]
    try:
        tokens = _token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": row["refresh_token"],
            },
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 400:
            # invalid_grant: the refresh token was revoked or expired —
            # only a fresh SSO login can recover, so say so instead of
            # surfacing a bare 400 from the token endpoint.
            raise RuntimeError(
                f"EVE SSO rejected character {character_id}'s refresh "
                "token — re-authenticate from the ESI tab"
            ) from exc
        raise
    _store_tokens(conn, tokens)
    return tokens["access_token"]


# ---------------------------------------------------------------------------
# Login flow (PKCE; the web UI drives it and /sso/callback completes it)
# ---------------------------------------------------------------------------


def authorize_url() -> tuple[str, str, str]:
    """(auth_url, code_verifier, state) for an SSO login.

    redirect_uri is config.CALLBACK_URL — one fixed string that must match
    the callback registered at developers.eveonline.com byte for byte.
    Building it from the live request host instead is what produced the old
    "SSO state mismatch" dead-end: browsing 127.0.0.1 while localhost was
    registered sends a redirect_uri CCP rejects. EVE SSO v2's PKCE token
    exchange (complete_login) sends no redirect_uri, so nothing downstream
    needs the value.
    """
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(16)
    url = SSO_AUTHORIZE_URL + "?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "redirect_uri": config.CALLBACK_URL,
            "client_id": client_id(),
            "scope": " ".join(REQUESTED_SCOPES),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return url, verifier, state


def complete_login(conn, code: str, verifier: str) -> tuple[int, str]:
    """Exchange an authorization code and store the character's tokens."""
    tokens = _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
        },
    )
    return _store_tokens(conn, tokens)


# ---------------------------------------------------------------------------
# Authenticated requests
# ---------------------------------------------------------------------------


def _get(
    conn, character_id: int, path: str, params: dict | None = None,
    retry_429: bool = True,
):
    """Authenticated GET returning (json, headers). Retries once on 401.
    retry_429 is forwarded only when False, so a test's esi_request stand-in
    with the original signature keeps working."""
    extra = {} if retry_429 else {"retry_429": False}
    for attempt in (1, 2):
        token = access_token(conn, character_id)
        resp = esi_request(
            f"{ESI_BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            **extra,
        )
        if resp.status_code == 401 and attempt == 1:
            conn.execute(
                "UPDATE esi_token SET expires_at = NULL WHERE character_id = ?",
                (character_id,),
            )
            continue
        resp.raise_for_status()
        return resp.json(), resp.headers
    raise RuntimeError("unreachable")


def _get_paginated(
    conn, character_id: int, path: str, retry_429: bool = True,
    params: dict | None = None,
) -> list:
    """Every page of a paginated endpoint. params (v1.29 revision 7: the
    job feeds' include_completed) ride along on every page request,
    merged under the page number."""
    extra = {} if retry_429 else {"retry_429": False}
    base = dict(params or {})
    data, headers = _get(
        conn, character_id, path, {**base, "page": 1}, **extra
    )
    pages = _int_header(headers, "X-Pages", 1)
    for page in range(2, pages + 1):
        more, _ = _get(
            conn, character_id, path, {**base, "page": page}, **extra
        )
        data.extend(more)
    return data


def character_with_scope(conn, scope: str) -> int | None:
    """First authenticated character whose token carries the scope."""
    for row in conn.execute("SELECT character_id, scopes FROM esi_token"):
        if scope in (row["scopes"] or "").split():
            return row["character_id"]
    return None


def fetch_structure_orders(conn, character_id: int, structure_id: int) -> list:
    """Every market order in one structure (requires docking access and the
    structure-markets scope; the endpoint has no per-type filter)."""
    return _get_paginated(
        conn, character_id, f"/markets/structures/{structure_id}/"
    )


def fetch_assets(conn, character_id: int) -> list:
    return _get_paginated(conn, character_id, f"/characters/{character_id}/assets/")


def fetch_industry_jobs(conn, character_id: int) -> list:
    """The character's industry jobs, completed ones included (the last 90
    days — v1.29 revision 7: a delivered final job of the current cycle
    still counts toward its wave; refresh_state sorts them by status)."""
    data, _ = _get(
        conn,
        character_id,
        f"/characters/{character_id}/industry/jobs/",
        dict(_JOB_FEED_PARAMS),
    )
    return data


def fetch_character_wallet(conn, character_id: int) -> float:
    data, _ = _get(conn, character_id, f"/characters/{character_id}/wallet/")
    return float(data)


def character_corporation_id(character_id: int) -> int:
    """Public endpoint — no auth needed."""
    resp = esi_request(f"{ESI_BASE}/characters/{character_id}/")
    resp.raise_for_status()
    return resp.json()["corporation_id"]


def corporation_name(corporation_id: int) -> str | None:
    """Public endpoint — no auth needed."""
    resp = esi_request(f"{ESI_BASE}/corporations/{corporation_id}/")
    resp.raise_for_status()
    return resp.json().get("name")


# Corp endpoints need in-game roles (assets: Director; industry jobs:
# Factory Manager; wallets: Accountant). A 403 just means this character
# lacks the role — it returns None (distinguishable from empty data), so
# refresh_state can try the next pool character for that endpoint family.


def fetch_corp_assets(
    conn, character_id: int, corporation_id: int
) -> list | None:
    try:
        return _get_paginated(
            conn, character_id, f"/corporations/{corporation_id}/assets/"
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return None
        raise


def fetch_corp_industry_jobs(
    conn, character_id: int, corporation_id: int
) -> list | None:
    try:
        # Paginated endpoint (unlike the character equivalent) — a single
        # _get silently dropped corp jobs beyond page 1. Completed jobs
        # included (90 days, v1.29 revision 7) — see fetch_industry_jobs.
        return _get_paginated(
            conn,
            character_id,
            f"/corporations/{corporation_id}/industry/jobs/",
            params=_JOB_FEED_PARAMS,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return None
        raise


def fetch_corp_wallets(
    conn, character_id: int, corporation_id: int
) -> float | None:
    """Total ISK across all corp wallet divisions (None without the role)."""
    try:
        data, _ = _get(
            conn, character_id, f"/corporations/{corporation_id}/wallets/"
        )
        return sum(d.get("balance", 0.0) for d in data)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return None
        raise


# ---------------------------------------------------------------------------
# Ledger feeds (v1.27.0): sell orders, wallet transactions, contracts
# ---------------------------------------------------------------------------
# Thin wrappers over _get / _get_paginated, one module-level function per
# endpoint, so tests monkeypatch them the way test_esi patches the
# refresh_state fetchers. Corp fetchers return None on 403 (no role) like
# fetch_corp_assets; the contract ITEM fetchers return None on 404 only
# (the contract is gone) and let a 403 raise, because the ledger tries the
# next candidate token on a 403 and must tell the two apart. from_id is
# sent only when given: httpx renders {"from_id": None} as "?from_id=" and
# ESI answers 400.


def _lget(conn, character_id: int, path: str, params: dict | None = None):
    """The ledger's authenticated GET: a 429 comes straight back (its
    15-minute rate group is stopped by the caller, never slept through)."""
    return _get(conn, character_id, path, params, retry_429=False)


def _lpaged(conn, character_id: int, path: str) -> list:
    return _get_paginated(conn, character_id, path, retry_429=False)


def _from_id_params(from_id) -> dict | None:
    return None if from_id is None else {"from_id": int(from_id)}


def _none_on_403(fetch):
    try:
        return fetch()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return None
        raise


def _none_on_404(fetch):
    try:
        return fetch()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


def fetch_character_orders(conn, character_id: int) -> list:
    """Open orders — an unpaged endpoint (verified against the live spec)."""
    data, _ = _lget(conn, character_id, f"/characters/{character_id}/orders/")
    return data


def fetch_character_order_history(conn, character_id: int) -> list:
    """Cancelled and expired orders of the last 90 days (paged)."""
    return _lpaged(
        conn, character_id, f"/characters/{character_id}/orders/history/"
    )


def fetch_character_transactions(conn, character_id: int, from_id=None) -> list:
    """The newest page of wallet transactions, or the page before from_id."""
    data, _ = _lget(
        conn,
        character_id,
        f"/characters/{character_id}/wallet/transactions/",
        _from_id_params(from_id),
    )
    return data


def fetch_character_contracts(conn, character_id: int) -> list:
    return _lpaged(
        conn, character_id, f"/characters/{character_id}/contracts/"
    )


def fetch_character_contract_items(
    conn, character_id: int, contract_id: int
) -> list | None:
    def fetch():
        data, _ = _lget(
            conn,
            character_id,
            f"/characters/{character_id}/contracts/{contract_id}/items/",
        )
        return data

    return _none_on_404(fetch)


def fetch_corp_orders(conn, character_id: int, corporation_id: int) -> list | None:
    """Open corp orders (Accountant or Trader); None without the role."""
    return _none_on_403(
        lambda: _lpaged(
            conn, character_id, f"/corporations/{corporation_id}/orders/"
        )
    )


def fetch_corp_order_history(
    conn, character_id: int, corporation_id: int
) -> list | None:
    return _none_on_403(
        lambda: _lpaged(
            conn, character_id, f"/corporations/{corporation_id}/orders/history/"
        )
    )


def fetch_corp_transactions(
    conn, character_id: int, corporation_id: int, division: int, from_id=None
) -> list | None:
    """One wallet division's newest page, or the page before from_id
    (Accountant or Junior Accountant); None without the role."""

    def fetch():
        data, _ = _lget(
            conn,
            character_id,
            f"/corporations/{corporation_id}/wallets/{division}/transactions/",
            _from_id_params(from_id),
        )
        return data

    return _none_on_403(fetch)


def fetch_corp_contracts(
    conn, character_id: int, corporation_id: int
) -> list | None:
    return _none_on_403(
        lambda: _lpaged(
            conn, character_id, f"/corporations/{corporation_id}/contracts/"
        )
    )


def fetch_corp_contract_items(
    conn, character_id: int, corporation_id: int, contract_id: int
) -> list | None:
    def fetch():
        data, _ = _lget(
            conn,
            character_id,
            f"/corporations/{corporation_id}/contracts/{contract_id}/items/",
        )
        return data

    return _none_on_404(fetch)


# ---------------------------------------------------------------------------
# Asset -> solar system resolution
# ---------------------------------------------------------------------------

# A cached NULL resolution (403/404) is honored only this long: a docking
# 403 is ACL state that changes, and one probe per dead location per day
# is cheap — a permanent NULL silently dropped that structure's assets
# from stock forever.
_LOCATION_MISS_TTL = timedelta(hours=24)


def _cached_miss_fresh(fetched_at: str | None) -> bool:
    """False for a legacy (pre-TTL, unstamped) or expired NULL row — both
    re-probe; junk timestamps count as expired."""
    if not fetched_at:
        return False
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(fetched_at)
    except (TypeError, ValueError):
        return False
    return age < _LOCATION_MISS_TTL


def _resolve_location(
    conn,
    character_id: int,
    location_id: int,
    memo: dict[int, int | None] | None = None,
) -> int | None:
    """Solar system for a station/structure id, cached in location_system.
    Returns None when unresolvable.

    Only DEFINITIVE answers are cached: a resolved system (permanent), or
    a 403/404 (no docking access / gone) cached as NULL with a fetched_at
    stamp and re-probed after _LOCATION_MISS_TTL — access can be granted
    and structures reanchor. A transient failure (5xx surviving retries,
    throttling) returns None WITHOUT caching, so the next refresh retries
    — a cached NULL used to silently drop that location's assets forever.
    `memo` (per-refresh) bounds repeat lookups within one pull."""
    if memo is not None and location_id in memo:
        return memo[location_id]
    row = conn.execute(
        "SELECT solar_system_id, fetched_at FROM location_system "
        "WHERE location_id = ?",
        (location_id,),
    ).fetchone()
    if row is not None:
        cached = row["solar_system_id"]
        if cached is not None or _cached_miss_fresh(row["fetched_at"]):
            if memo is not None:
                memo[location_id] = cached
            return cached
        # stale/legacy NULL row: fall through and re-probe (heals in place)
    system_id = None
    definitive = False
    try:
        if location_id < 64_000_000:  # NPC station range (also covers 60m ids)
            resp = esi_request(f"{ESI_BASE}/universe/stations/{location_id}/")
            if resp.status_code == 200:
                system_id = resp.json().get("system_id")
                definitive = True
            elif resp.status_code in (403, 404):
                definitive = True
        else:  # player structure
            data, _ = _get(
                conn, character_id, f"/universe/structures/{location_id}/"
            )
            system_id = data.get("solar_system_id")
            definitive = True
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404):
            definitive = True
    if definitive:
        conn.execute(
            "INSERT OR REPLACE INTO location_system "
            "(location_id, solar_system_id, fetched_at) VALUES (?, ?, ?)",
            (location_id, system_id, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    if memo is not None:
        memo[location_id] = system_id
    return system_id


def resolve_location(
    conn, character_id: int, location_id: int, memo: dict | None = None
) -> int | None:
    """Public name for _resolve_location: the Ledger resolves sale, order
    and contract locations through the same cache (tests patch either)."""
    return _resolve_location(conn, character_id, location_id, memo)


def _aggregate_by_system(
    conn,
    character_id: int,
    assets: list,
    memo: dict | None = None,
    *,
    count_fitted: bool = True,
    ref=None,
) -> dict[int, dict[int, int]]:
    """{solar_system_id: {type_id: quantity}} for an asset list (character
    or corporation). Assets inside containers count — their location chain
    is walked to the top before resolving — except anything inside an
    Asset Safety Wrap, which is locked and skipped. With count_fitted False,
    fitted/loaded items and assets deployed in space are skipped (v1.9,
    settings.count_fitted_stock; see _fitted_or_deployed)."""
    by_item_id = {a["item_id"]: a for a in assets}
    result: dict[int, dict[int, int]] = {}
    for asset in assets:
        if not count_fitted and _fitted_or_deployed(asset, ref):
            continue
        top = asset
        seen = set()
        # Any AssetSafety link in the containment chain (the wrap itself,
        # or anything packed inside it) means the item sits in EVE's asset
        # safety, locked 5-20 days — not usable stock.
        in_asset_safety = top.get("location_flag") == "AssetSafety"
        while (
            not in_asset_safety
            and top["location_id"] in by_item_id
            and top["item_id"] not in seen
        ):
            seen.add(top["item_id"])
            top = by_item_id[top["location_id"]]
            in_asset_safety = top.get("location_flag") == "AssetSafety"
        if in_asset_safety:
            continue
        if top["location_type"] == "solar_system":
            system_id = top["location_id"]
        else:
            system_id = _resolve_location(
                conn, character_id, top["location_id"], memo
            )
        if system_id is None:
            continue
        bucket = result.setdefault(system_id, {})
        bucket[asset["type_id"]] = (
            bucket.get(asset["type_id"], 0) + asset["quantity"]
        )
    return result


def assets_by_system(conn, character_id: int) -> dict[int, dict[int, int]]:
    return _aggregate_by_system(conn, character_id, fetch_assets(conn, character_id))


# ---------------------------------------------------------------------------
# State refresh (Phase 1) — persisted; planning reads the stored snapshot
# ---------------------------------------------------------------------------

# Net Worth (schema 15): the capture that follows an ESI update values the
# very payloads refresh_state just pulled, so it does not pull every asset
# page twice. Inside `with raw_capture() as raw:` refresh_state files what
# it fetched under ("corp_of", character_id), ("corp_assets" / "corp_jobs" /
# "corp_wallet", corporation_id) and ("char_assets" / "char_jobs" /
# "char_wallet", character_id) — only the feeds it actually read (its own
# toggles gate them; networth fetches whatever is missing). Review
# 2026-12-05: the block also spans the Ledger's sales pull, which files the
# open orders and contracts listings it read whole (ledger._file_listing:
# "char_orders" / "char_contracts" by character, "corp_orders" /
# "corp_contracts" / "corp_contracts_via" by corporation), so the capture
# does not ask the same rate-limited endpoints twice in one update. A
# ContextVar, not an argument: the tests' refresh_state and pull_sales
# stand-ins keep their (conn, ref) signature, and concurrent requests never
# share a dict.
_RAW: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "magoo_esi_raw", default=None
)


@contextlib.contextmanager
def raw_capture():
    raw: dict = {}
    token = _RAW.set(raw)
    try:
        yield raw
    finally:
        _RAW.reset(token)


def _remember(kind: str, owner_id: int, payload) -> None:
    raw = _RAW.get()
    if raw is not None:
        raw[(kind, owner_id)] = payload


def refresh_state(conn, ref) -> dict:
    """Pull assets, jobs, and wallets from ESI for the whole pool and persist
    them as an esi_snapshot row.

    Scope (decisions 2026-08-20, per-corp/-character toggles 2026-08-25):
    - Stock on hand counts CORPORATION assets (per-corp opt-out via
      esi_corp.count_assets — an opted-out corp skips the assets pull
      entirely), plus PERSONAL hangars only for characters whose
      count_assets flag is on (default off). Both filtered to tracked
      systems, both under the fitted-stock rule.
    - esi_corp.count_jobs / count_wallet likewise skip that corp's jobs /
      wallets pull (defaults on). Corp jobs installed by pool characters
      still arrive via their CHARACTER feed, so opting a corp's jobs out
      only drops jobs installed by non-pool members.
    - In-progress output counts from corp AND personal jobs (personal job
      output is delivered into corp hangars), filtered by delivery
      location to tracked systems. An unresolvable delivery location KEEPS
      the credit — wrongly dropping it would double-build.
    - Slot capacity is user-entered. The corp feed runs FIRST and claims
      corp jobs in the job_id dedup: every corp-feed job counts toward the
      active-job counts (corp ESI carries installer and end date, so corp
      auth alone covers corp-hangar jobs — 2026-08-25). Their end dates
      are still stored (job_ends), but since v1.29 revision 6 (user
      ruling R2 2026-09-28) no planning step reads them — the pools are
      the Settings' pools as entered — so the counts feed only the
      active-job figure in the update's flash and on the dashboard.
      include_job_slots gates only the character's remaining PERSONAL
      jobs; include_assets gates the character's wallet contribution to
      buying power.
    - job_starts (v1.29 revision 7, user ruling 2026-09-29): {product
      type_id: [[start_date, units], ...]} — one entry per MANUFACTURING
      or REACTION job of that product, units = runs x portion exactly as
      the in_progress credit (same tracked-system filter, same corp /
      character job_id dedup; lab jobs are never recorded). The engine
      counts the units of jobs started after the current buying cycle's
      cut as this cycle's wave already installed and plans only the
      rest. start_date is ESI's own ISO '...Z' text, kept verbatim (the
      engine parses it — never compare it as text with SQLite's
      'YYYY-MM-DD HH:MM:SS'); a job without one records nothing.
      Recorded for active, paused and ready jobs AND for delivered ones:
      the job feeds ask for completed jobs (include_completed, 90 days),
      so a final of this cycle that already finished and was delivered
      still counts toward its wave — otherwise it would drop out and the
      next re-plan would plan the whole wave again (contract amendment
      4). A delivered job records its start ONLY: its output is on hand,
      so it never credits in_progress, the active-job counts or
      job_ends — and its entry is [start_date, units, 1], the 1 marking
      it delivered (2026-12-19, for the special orders' schedule). Delivered jobs of older cycles arrive too (the cut
      excludes them), so the job payloads and this map grow with up to
      90 days of history. cancelled / reverted jobs record nothing.
      Old format: revision 6 stored {type_id: latest start_date text};
      store.latest_esi_snapshot reads that scalar format as None (not
      recorded — the plan sizes the full wave), never as a start.
    - industry_job (user ruling 2026-10-24, schema 13): every
      manufacturing / reaction job the feeds report — the same
      tracked-system filter and job_id dedup as job_starts, lab jobs
      never — is upserted into the durable job record
      (store.save_industry_jobs) with the status it carries NOW,
      cancelled and reverted included, so a job an earlier update saw
      active stops counting once it is cancelled. An executed run's
      Profit tab counts the final jobs recorded as started inside its
      buying cycle (costing.hull_cost); the record outlives ESI's 90-day
      history, which the snapshot's job_starts does not.
    - Corp endpoints are tried per endpoint FAMILY across pool characters
      until one holds the role (roles differ per endpoint: Director /
      Factory Manager / Accountant), instead of burning the corp on the
      first character enumerated.
    """
    tracked = store.tracked_systems(conn)
    pool = store.pool_characters(conn)
    count_fitted = store.get_settings(conn).count_fitted_stock
    slot_ids = {
        c["character_id"] for c in pool if c["include_job_slots"]
    }
    on_hand: dict[int, int] = {}
    in_progress: dict[int, int] = {}
    active_jobs = {config.ACTIVITY_MANUFACTURING: 0, config.ACTIVITY_REACTION: 0}
    job_ends: dict[int, list] = {
        config.ACTIVITY_MANUFACTURING: [],
        config.ACTIVITY_REACTION: [],
    }
    job_starts: dict[int, list[list]] = {}
    job_rows: list[dict] = []
    character_isk = 0.0
    corporation_isk = 0.0
    seen_job_ids: set[int] = set()
    location_memo: dict[int, int | None] = {}

    def add_stock(stock_by_system: dict[int, dict[int, int]]) -> None:
        for system_id, stock in stock_by_system.items():
            # Empty tracked list = no filter (count everything).
            if tracked and system_id not in tracked:
                continue
            for type_id, qty in stock.items():
                on_hand[type_id] = on_hand.get(type_id, 0) + qty

    def add_jobs(
        jobs: list, resolver_id: int, count_all_slots: bool = False
    ) -> None:
        for job in jobs:
            # Delivered jobs (completed history, v1.29 revision 7) pass the
            # dedup, the tracked-system filter and the lab exclusion but
            # record their start only; every other non-active status
            # (cancelled, reverted — `dead`) credits nothing in any map,
            # yet since schema 13 still reaches the durable job record at
            # the bottom, so a job an earlier update saw active stops
            # counting as installed once ESI reports it cancelled.
            status = job.get("status")
            delivered = status == _DELIVERED_JOB_STATUS
            dead = status not in _ACTIVE_JOB_STATUSES and not delivered
            if job.get("job_id") in seen_job_ids:
                continue  # same job visible via character AND corp endpoints
            seen_job_ids.add(job.get("job_id"))
            activity = (
                config.ACTIVITY_REACTION
                if job["activity_id"] in _REACTION_JOB_ACTIVITIES
                else config.ACTIVITY_MANUFACTURING
                if job["activity_id"] == 1
                else None
            )
            lab = job["activity_id"] in _LAB_JOB_ACTIVITIES
            if activity is None and not lab:
                continue  # research (3/4): not tracked at all
            if lab and (delivered or dead):
                continue  # delivered lab output is stock; no start kept
            # Slot counting is location-blind: the line is busy wherever
            # the job runs. The corp feed (processed first, so it claims
            # corp jobs in the dedup) counts every job it pulled — corp
            # ESI carries installer and end date, so corp auth alone
            # suffices (2026-08-25). Character feeds count only their
            # slot-flagged installer's remaining (personal) jobs. Lab
            # jobs never touch the pools ("T2 invention chain" decision).
            if not delivered and not dead and activity is not None and (
                count_all_slots or job.get("installer_id") in slot_ids
            ):
                active_jobs[activity] += 1
                if job.get("end_date"):
                    job_ends[activity].append(job["end_date"])
            if lab and job["activity_id"] == config.ACTIVITY_COPYING:
                # A copy job's product IS the copied blueprint. ESI marks
                # product_type_id optional; blueprint_type_id is always
                # present, so it is the robust key. Credited in licensed
                # RUNS (copies × runs per copy — the Invention tab plans
                # copies at the blueprint's max runs, and an attempt
                # consumes one run); a record without licensed_runs
                # counts one run per copy.
                product_id = (
                    job.get("blueprint_type_id")
                    or job.get("product_type_id")
                )
                if product_id and ref.is_invention_product(product_id):
                    # A copy job on a T2/T3 blueprint ORIGINAL shares its
                    # key with activity-8 attempts on the same invented
                    # type, and the engine converts that key at the
                    # invention chance — 100 licensed runs would read as
                    # 100 attempts (review 2026-09-01). Such copies are
                    # not modelled: they count once delivered, as stock.
                    continue
            else:
                # Manufacturing/reactions: the built item. Invention: the
                # invented blueprint type — credited in RAW ATTEMPTS; the
                # engine converts to expected copies via floor(runs × P).
                product_id = job.get("product_type_id")
            if not product_id:
                continue
            # Output delivering into an untracked system will never appear
            # in tracked stock — crediting it would suppress builds forever.
            if tracked:
                delivery = (
                    job.get("output_location_id")
                    or job.get("facility_id")
                    or job.get("location_id")
                    or job.get("station_id")
                )
                if delivery:
                    system_id = _resolve_location(
                        conn, resolver_id, delivery, location_memo
                    )
                    if system_id is not None and system_id not in tracked:
                        continue
            portion = 1
            if not lab:
                # Blueprints have no portion — never let a coincidental
                # product lookup scale a lab credit.
                blueprint = ref.blueprint_for_product(product_id)
                portion = blueprint.portion_size if blueprint else 1
            elif job["activity_id"] == config.ACTIVITY_COPYING:
                portion = max(1, int(job.get("licensed_runs") or 1))
            units = job.get("runs", 0) * portion
            if not delivered and not dead:
                in_progress[product_id] = (
                    in_progress.get(product_id, 0) + units
                )
            started = job.get("start_date")
            if activity is not None and started:
                if not dead:
                    # One entry per job, the same units as the in_progress
                    # credit (a delivered job's units are on hand instead).
                    # ESI's ISO text kept verbatim; the engine parses it.
                    # A DELIVERED job's entry carries a third element
                    # (1): its output is in the hangar. The wave rule
                    # counts it all the same; the special orders'
                    # schedule, which sets this cycle's jobs IN FLIGHT
                    # aside, does not (engine._jobs_this_cycle).
                    job_starts.setdefault(product_id, []).append(
                        [str(started), units, 1] if delivered
                        else [str(started), units]
                    )
                # The durable record takes every status: the row's status
                # is what decides whether it counts (store.installed_units).
                job_rows.append(
                    {
                        "job_id": job.get("job_id"),
                        "type_id": product_id,
                        "activity_id": activity,
                        "start_date": str(started),
                        "runs": job.get("runs", 0),
                        "units": units,
                        "status": status,
                        # The timer end and the delivery to the hangar
                        # (schema 14): the for-sale hold reads when a
                        # job's output could first be sold.
                        "end_date": job.get("end_date"),
                        "completed_date": job.get("completed_date"),
                    }
                )

    # Corporation data FIRST: per distinct corp, each endpoint family
    # retried across the pool until a character with the role answers
    # (None = 403). Who answered (and how many rows) is recorded per corp
    # for the ESI tab. Running before the character feeds lets the corp
    # feed claim corp jobs in the job_id dedup, so slot counting for them
    # follows the CORP toggle, not the installer's character flag.
    corp_prefs = store.corp_settings(conn)
    corp_records: dict[int, dict] = {}
    assets_done: set[int] = set()
    jobs_done: set[int] = set()
    wallets_done: set[int] = set()
    for character in pool:
        character_id = character["character_id"]
        corporation_id = character_corporation_id(character_id)
        _remember("corp_of", character_id, corporation_id)
        if corporation_id < 2_000_000:
            continue  # NPC corp
        record = corp_records.setdefault(
            corporation_id,
            {
                "corporation_id": corporation_id,
                "corporation_name": corporation_name(corporation_id),
                "assets_via": None,
                "jobs_via": None,
                "wallet_via": None,
                "asset_rows": None,
                "job_rows": None,
            },
        )
        pref = corp_prefs.get(corporation_id)
        counts = {
            "assets": pref is None or pref["count_assets"],
            "jobs": pref is None or pref["count_jobs"],
            "wallet": pref is None or pref["count_wallet"],
        }
        if corporation_id not in assets_done and counts["assets"]:
            corp_assets = fetch_corp_assets(conn, character_id, corporation_id)
            if corp_assets is not None:
                _remember("corp_assets", corporation_id, corp_assets)
                assets_done.add(corporation_id)
                record["assets_via"] = character_id
                record["asset_rows"] = len(corp_assets)
                add_stock(
                    _aggregate_by_system(
                        conn,
                        character_id,
                        corp_assets,
                        location_memo,
                        count_fitted=count_fitted,
                        ref=ref,
                    )
                )
        if corporation_id not in jobs_done and counts["jobs"]:
            corp_jobs = fetch_corp_industry_jobs(
                conn, character_id, corporation_id
            )
            if corp_jobs is not None:
                _remember("corp_jobs", corporation_id, corp_jobs)
                jobs_done.add(corporation_id)
                record["jobs_via"] = character_id
                # Live jobs only: the feed now carries up to 90 days of
                # completed history too (v1.29 revision 7), which is not
                # what the ESI tab's "N jobs" means.
                record["job_rows"] = sum(
                    1 for j in corp_jobs
                    if j.get("status") in _ACTIVE_JOB_STATUSES
                )
                add_jobs(corp_jobs, character_id, count_all_slots=True)
        if corporation_id not in wallets_done and counts["wallet"]:
            corp_isk = fetch_corp_wallets(conn, character_id, corporation_id)
            if corp_isk is not None:
                _remember("corp_wallet", corporation_id, corp_isk)
                wallets_done.add(corporation_id)
                record["wallet_via"] = character_id
                corporation_isk += corp_isk

    store.upsert_esi_corps(
        conn, list(corp_records.values()), set(corp_records)
    )

    # Character feeds after the corp feed: whatever the dedup left them is
    # personal work (plus corp jobs of corps opted out of the jobs pull).
    for character in pool:
        character_id = character["character_id"]
        if character["include_assets"]:
            wallet = fetch_character_wallet(conn, character_id)
            _remember("char_wallet", character_id, wallet)
            character_isk += wallet
        if character["count_assets"]:
            personal_assets = fetch_assets(conn, character_id)
            _remember("char_assets", character_id, personal_assets)
            add_stock(
                _aggregate_by_system(
                    conn,
                    character_id,
                    personal_assets,
                    location_memo,
                    count_fitted=count_fitted,
                    ref=ref,
                )
            )
        personal_jobs = fetch_industry_jobs(conn, character_id)
        _remember("char_jobs", character_id, personal_jobs)
        add_jobs(personal_jobs, character_id)

    # The durable job record first (schema 13), then the snapshot: a
    # snapshot is superseded by the next pull, the record is for good.
    store.save_industry_jobs(conn, job_rows)
    store.save_esi_snapshot(
        conn,
        on_hand,
        in_progress,
        active_jobs,
        character_isk,
        corporation_isk,
        job_ends=job_ends,
        job_starts=job_starts,
    )
    return {
        "on_hand": on_hand,
        "in_progress": in_progress,
        "active_jobs": active_jobs,
        "character_isk": character_isk,
        "corporation_isk": corporation_isk,
        "job_ends": job_ends,
        "job_starts": job_starts,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    conn = store.connect()
    store.ensure_schema(conn, profile=store.FIRST_RUN_PROFILE)
    command = argv[0] if argv else "status"
    if command == "status":
        rows = conn.execute(
            "SELECT p.character_id, p.character_name, p.include_assets, "
            "p.include_job_slots, t.expires_at FROM pool_character p "
            "LEFT JOIN esi_token t USING (character_id)"
        ).fetchall()
        if not rows:
            print("no characters in the pool — log in from the Magoo window")
        for row in rows:
            print(
                f"{row['character_name']} ({row['character_id']}) "
                f"assets={'y' if row['include_assets'] else 'n'} "
                f"slots={'y' if row['include_job_slots'] else 'n'} "
                f"token_expires={row['expires_at']}"
            )
    elif command == "test":
        from .refdata import Refdata

        ref = Refdata()
        t0 = time.monotonic()
        state = refresh_state(conn, ref)
        print(f"state refreshed in {time.monotonic() - t0:.1f}s:")
        print(f"  distinct types on hand: {len(state['on_hand'])}")
        print(f"  in-progress products:   {len(state['in_progress'])}")
        print(f"  active jobs:            {state['active_jobs']}")
        print(f"  character ISK:          {state['character_isk']:,.0f}")
        print(f"  corporation ISK:        {state['corporation_isk']:,.0f}")
    else:
        print(f"unknown command {command!r}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
