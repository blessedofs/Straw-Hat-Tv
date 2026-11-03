#!/usr/bin/env python3
from __future__ import annotations

import base64
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import requests

SERIES_ID = "GRMG8ZQZR"
SERIES_NAME = "One Piece"
LOCALE = "en-US"

BASE = "https://www.crunchyroll.com"
TOKEN_URL = f"{BASE}/auth/v1/token"
SEASONS_URL = f"{BASE}/content/v2/cms/series/{SERIES_ID}/seasons"
EPISODES_URL = f"{BASE}/content/v2/cms/seasons/{{season_id}}/episodes"

OUT_FILE = Path("crunchyroll-map.json")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)

FALLBACK_ANON_BASIC = (
    "Basic "
    "dC1rZGdwMmg4YzNqdWI4Zm4wZnE6eWZMRGZNZnJZdktYaDRKWFMxTEVJMmNDcXUxdjVXYW4="
)


def response_data(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("data", "items", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
    return []


def discover_anon_basic(session: requests.Session) -> str | None:
    candidates = [
        f"{BASE}/",
        f"{BASE}/en/",
        f"{BASE}/series/{SERIES_ID}/one-piece",
    ]
    patterns = [
        r'"anonClientId"\s*:\s*"([^"]+)"',
        r'"anon_client_id"\s*:\s*"([^"]+)"',
        r'anonClientId\\?"\s*:\s*\\?"([^"\\]+)',
    ]

    for url in candidates:
        try:
            r = session.get(url, timeout=25)
            r.raise_for_status()
            text = r.text
        except Exception as exc:
            print(f"[auth] Could not inspect {url}: {exc}")
            continue

        for pattern in patterns:
            match = re.search(pattern, text, re.I)
            if not match:
                continue
            client_id = match.group(1).strip()
            if not client_id:
                continue
            encoded = base64.b64encode(f"{client_id}:".encode()).decode()
            print(f"[auth] Discovered anonymous web client: {client_id}")
            return f"Basic {encoded}"

    return None


def get_token_with_basic(session: requests.Session, basic: str) -> str:
    headers = {
        "Authorization": basic,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }

    bodies = [
        {
            "grant_type": "client_id",
            "scope": "offline_access",
        },
        {
            "grant_type": "client_id",
            "scope": "offline_access",
            "device_id": str(uuid.uuid4()),
            "device_type": "Chrome on Mac",
        },
    ]

    last_error = None
    for body in bodies:
        try:
            r = session.post(TOKEN_URL, headers=headers, data=body, timeout=25)
            if r.ok:
                payload = r.json()
                token = payload.get("access_token")
                if token:
                    return token
            last_error = f"HTTP {r.status_code}: {r.text[:500].replace(chr(10), ' ')}"
        except Exception as exc:
            last_error = str(exc)

    raise RuntimeError(last_error or "Token request failed")


def get_public_token(session: requests.Session) -> str:
    attempts = []
    discovered = discover_anon_basic(session)
    if discovered:
        attempts.append(("discovered anonymous web client", discovered))
    attempts.append(("fallback anonymous client", FALLBACK_ANON_BASIC))

    errors = []
    seen = set()

    for label, basic in attempts:
        if basic in seen:
            continue
        seen.add(basic)

        try:
            print(f"[auth] Trying {label}...")
            token = get_token_with_basic(session, basic)
            print(f"[auth] Public metadata token acquired with {label}.")
            return token
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            print(f"[auth] {label} failed: {exc}")

    raise RuntimeError(
        "Could not obtain a Crunchyroll public metadata token.\n"
        + "\n".join(errors)
    )


def api_get(
    session: requests.Session,
    token: str,
    url: str,
    *,
    params: dict | None = None,
) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    final_params = {"locale": LOCALE}
    if params:
        final_params.update(params)

    r = session.get(url, headers=headers, params=final_params, timeout=30)

    if r.status_code in (429, 500, 502, 503, 504):
        r = session.get(url, headers=headers, params=final_params, timeout=30)

    if not r.ok:
        raise RuntimeError(
            f"Crunchyroll metadata request failed: HTTP {r.status_code} "
            f"{r.text[:400]}"
        )

    payload = r.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Crunchyroll returned an unexpected metadata response.")
    return payload


def episode_number(ep: dict) -> int | None:
    for value in (
        ep.get("episode"),
        ep.get("episode_number"),
        ep.get("sequence_number"),
    ):
        if isinstance(value, int):
            return value if value > 0 else None
        if isinstance(value, float) and value.is_integer():
            number = int(value)
            return number if number > 0 else None
        if isinstance(value, str):
            value = value.strip()
            if re.fullmatch(r"\d{1,4}", value):
                number = int(value)
                return number if number > 0 else None
    return None


def direct_url(ep: dict) -> str | None:
    episode_id = str(ep.get("id") or "").strip()
    if not re.fullmatch(r"[A-Z0-9]+", episode_id, re.I):
        return None

    slug = str(ep.get("slug_title") or ep.get("slug") or "").strip()
    if slug:
        slug = re.sub(r"[^a-zA-Z0-9-]+", "-", slug).strip("-").lower()
        if slug:
            return f"{BASE}/watch/{episode_id}/{slug}"

    return f"{BASE}/watch/{episode_id}"


def season_is_usable(season: dict) -> bool:
    audio = str(
        season.get("audio_locale")
        or season.get("audioLocale")
        or ""
    ).strip()

    if audio and audio.lower() not in ("ja-jp", "ja"):
        return False

    title = str(season.get("title") or "").lower()
    dub_markers = (
        "english dub",
        "spanish dub",
        "portuguese dub",
        "german dub",
        "french dub",
        "arabic dub",
        "hindi dub",
    )
    return not any(marker in title for marker in dub_markers)


def fetch_seasons(session: requests.Session, token: str) -> list[dict]:
    payload = api_get(
        session,
        token,
        SEASONS_URL,
        params={"preferred_audio_language": "ja-JP"},
    )
    seasons = response_data(payload)
    if not seasons:
        raise RuntimeError("Crunchyroll returned no One Piece seasons.")
    return seasons


def fetch_season_episodes(
    session: requests.Session,
    token: str,
    season_id: str,
) -> list[dict]:
    url = EPISODES_URL.format(season_id=season_id)
    episodes = []
    start = 0
    page_size = 100

    for _ in range(50):
        payload = api_get(
            session,
            token,
            url,
            params={
                "start": start,
                "n": page_size,
                "preferred_audio_language": "ja-JP",
            },
        )

        page = response_data(payload)
        if not page:
            break

        episodes.extend(page)

        if len(page) < page_size:
            break

        start += len(page)

    return episodes


def load_existing_map() -> dict[int, str]:
    if not OUT_FILE.exists():
        return {}

    try:
        raw = json.loads(OUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

    source = raw.get("episodes", raw) if isinstance(raw, dict) else {}
    out = {}

    if isinstance(source, dict):
        for key, value in source.items():
            try:
                number = int(key)
            except Exception:
                continue

            if isinstance(value, str) and value.startswith(
                "https://www.crunchyroll.com/watch/"
            ):
                out[number] = value

    return out


def main() -> int:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    print(f"Building Crunchyroll map for {SERIES_NAME} ({SERIES_ID})")

    token = get_public_token(session)
    seasons = fetch_seasons(session, token)

    print(f"[catalog] Crunchyroll returned {len(seasons)} season entries.")

    generated = {}
    skipped_seasons = 0
    specials = 0
    duplicate_numbers = 0

    for season in seasons:
        season_id = str(season.get("id") or "").strip()
        if not season_id:
            continue

        if not season_is_usable(season):
            skipped_seasons += 1
            continue

        title = season.get("title") or season_id
        episodes = fetch_season_episodes(session, token, season_id)
        print(f"[catalog] {title}: {len(episodes)} episode objects")

        for ep in episodes:
            number = episode_number(ep)
            if number is None:
                specials += 1
                continue

            url = direct_url(ep)
            if not url:
                continue

            if number in generated:
                duplicate_numbers += 1
                continue

            generated[number] = url

    if not generated:
        raise RuntimeError("No numbered One Piece episodes were mapped.")

    existing = load_existing_map()
    merged = dict(existing)
    merged.update(generated)

    if len(merged) < 1000:
        raise RuntimeError(
            f"Safety check stopped the update: only {len(merged)} mapped "
            "episodes were available. Existing crunchyroll-map.json was not "
            "overwritten."
        )

    ordered = {str(number): merged[number] for number in sorted(merged)}

    output = {
        "series": SERIES_NAME,
        "seriesId": SERIES_ID,
        "region": "US",
        "mappedCount": len(ordered),
        "generator": "straw-hat-tv-public-metadata-v2",
        "episodes": ordered,
    }

    OUT_FILE.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print()
    print(f"Mapped this run: {len(generated)}")
    print(f"Preserved/merged total: {len(ordered)}")
    print(f"Skipped non-Japanese/dub season entries: {skipped_seasons}")
    print(f"Skipped specials/non-numbered items: {specials}")
    print(f"Ignored duplicate episode numbers: {duplicate_numbers}")
    print(f"Wrote: {OUT_FILE}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
