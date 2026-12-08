"""Pull the current Sleeper season for The Greatest League (Sunday Club).

Writes raw API responses to sleeper/raw/<season>/ so the build step (and
anyone else) can work offline from what Sleeper returned.

Stdlib only, so the GitHub Action needs no installs for this step.
To refresh on demand: use "Run workflow" on the Actions tab, or push any change to sleeper/*.py
(for example, edit this line).

Season rollover: Sleeper gives each new season a new league ID. If
config.json has no league for the current NFL season, this script looks
through the commissioner's leagues for that season and picks the one whose
previous_league_id points at the last league we know about.
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.sleeper.app/v1"
HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"


def get(path, retries=3, base=None):
    url = f"{base or API}{path}"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "sunday-club-almanac"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            if attempt == retries - 1:
                raise RuntimeError(f"GET {url} failed: {e}") from e
            time.sleep(2 * (attempt + 1))


def fetch_image(url, stem: Path):
    """Download an image; returns the saved file name, or None."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tgl-almanac"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
            ctype = r.headers.get("Content-Type", "")
    except Exception as e:  # noqa: BLE001
        print(f"Image {url} failed: {e}")
        return None
    if data[:3] == b"\xff\xd8\xff" or "jpeg" in ctype:
        ext = "jpg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n" or "png" in ctype:
        ext = "png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" or "webp" in ctype:
        ext = "webp"
    elif data[:3] == b"GIF":
        ext = "gif"
    else:
        print(f"Image {url}: not a recognised image ({ctype})")
        return None
    for old in stem.parent.glob(stem.name + ".*"):
        old.unlink()
    path = stem.with_suffix("." + ext)
    path.write_bytes(data)
    return path.name


def save(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def resolve_league(cfg, season):
    leagues = cfg.setdefault("leagues", {})
    if str(season) in leagues:
        return leagues[str(season)]
    known = sorted(leagues.items())
    if not known:
        sys.exit("config.json has no league IDs")
    last_season, last_id = known[-1]
    commish = cfg.get("lookup_user_id")
    if not commish:
        last_users = get(f"/league/{last_id}/users")
        owners = [u["user_id"] for u in last_users if u.get("is_owner")] or [last_users[0]["user_id"]]
        commish = owners[0]
    for lg in get(f"/user/{commish}/leagues/nfl/{season}") or []:
        if str(lg.get("previous_league_id")) == str(last_id):
            leagues[str(season)] = lg["league_id"]
            save(CONFIG, cfg)
            print(f"Found {season} league {lg['league_id']} (renewed from {last_id})")
            return lg["league_id"]
    print(f"No {season} league renewed from {last_id} yet; staying on {last_season}")
    return None


FLEX_SLOTS = {"FLEX": ("RB", "WR", "TE"), "SUPER_FLEX": ("QB", "RB", "WR", "TE"),
              "REC_FLEX": ("WR", "TE"), "WRRB_FLEX": ("WR", "RB")}


def slot_ok(slot, fpos):
    return any(p in FLEX_SLOTS.get(slot, (slot,)) for p in (fpos or []))


def week_stats(season, wk, key):
    """Who played in a week, and Sleeper's projections for it."""
    played, proj = set(), {}
    try:
        data = get(f"/stats/nfl/{season}/{wk}?season_type=regular", base="https://api.sleeper.app")
        rows = data if isinstance(data, list) else [dict(player_id=k, stats=v) for k, v in (data or {}).items()]
        for r in rows:
            st = r.get("stats") or {}
            if r.get("player_id") and (st.get("gp") or st.get("gms_active") or st.get("off_snp") or st.get(key)):
                played.add(str(r["player_id"]))
    except Exception as e:  # noqa: BLE001
        print(f"Week {wk} stats unavailable: {e}")
        return None, {}
    try:
        data = get(f"/projections/nfl/{season}/{wk}?season_type=regular"
                   "&position[]=QB&position[]=RB&position[]=WR&position[]=TE&position[]=K&position[]=DEF",
                   base="https://api.sleeper.app")
        rows = data if isinstance(data, list) else [dict(player_id=k, stats=v) for k, v in (data or {}).items()]
        for r in rows:
            st = r.get("stats") or {}
            if r.get("player_id") and st.get(key) is not None:
                proj[str(r["player_id"])] = float(st[key])
    except Exception as e:  # noqa: BLE001
        print(f"Week {wk} projections unavailable: {e}")
    return played, proj


def apply_autosubs(ms, played, proj, slots, players, max_subs, week_done):
    """Sleeper's auto-sub: a starter who didn't play is swapped for the
    highest-projected bench player at an eligible position who did play.
    Sleeper shows this in its app but not in the matchups feed."""
    subs_made = 0
    for m in ms:
        starters = list(m.get("starters") or [])
        spts = list(m.get("starters_points") or [])
        pts_map = m.get("players_points") or {}
        bench = [p for p in (m.get("players") or []) if p not in starters]
        made = []
        for i, sid in enumerate(starters):
            if len(made) >= max_subs or i >= len(slots) or not sid or sid == "0":
                continue
            if (spts[i] if i < len(spts) else 0) or sid in played:
                continue
            # still to play this week? only sub once he's out (no projection) or the week is done
            if not week_done and proj.get(sid):
                continue
            cands = [b for b in bench if b in played and slot_ok(slots[i], (players.get(b) or {}).get("fantasy_positions")
                                                                   or [(players.get(b) or {}).get("position")])]
            if not cands:
                continue
            best = max(cands, key=lambda b: (proj.get(b, 0), pts_map.get(b, 0) or 0))
            gain = pts_map.get(best, 0) or 0
            made.append({"slot": slots[i], "out": sid, "in": best, "pts": gain})
            starters[i] = best
            spts[i] = gain
            bench.remove(best)
        if made:
            m["points_raw"] = m.get("points")
            m["points"] = round((m.get("points") or 0) + sum(x["pts"] for x in made), 2)
            m["starters"], m["starters_points"], m["autosubs"] = starters, spts, made
            subs_made += len(made)
    return subs_made


def main():
    cfg = json.loads(CONFIG.read_text())
    state = get("/state/nfl")
    season = int(state.get("league_season") or state["season"])
    league_id = resolve_league(cfg, season)
    if league_id is None:
        return

    out = HERE / "raw" / str(season)
    league = get(f"/league/{league_id}")
    save(out / "state.json", state)
    save(out / "league.json", league)
    save(out / "users.json", get(f"/league/{league_id}/users"))
    save(out / "rosters.json", get(f"/league/{league_id}/rosters"))
    save(out / "winners_bracket.json", get(f"/league/{league_id}/winners_bracket") or [])
    save(out / "losers_bracket.json", get(f"/league/{league_id}/losers_bracket") or [])

    settings = league.get("settings", {})
    pws = int(settings.get("playoff_week_start", 15))
    last_week = int(settings.get("last_scored_leg") or 0)
    current = int(state.get("week") or 0) if int(state.get("season", 0)) == season else 18
    # Pull every regular-season week (future weeks give the schedule) plus playoffs.
    upto = min(max(last_week, current, pws - 1), pws + 3, 18)
    player_ids = set()
    for wk in range(1, upto + 1):
        data = get(f"/league/{league_id}/matchups/{wk}")
        if data:
            slim = []
            for m in data:
                # keep every field Sleeper sends (auto-subs and the like live outside the basics)
                row = dict(m)
                slim.append(row)
                player_ids.update(p for p in (m.get("starters") or []) if p and p != "0")
                player_ids.update((m.get("players_points") or {}).keys())
            save(out / f"matchups_wk{wk:02d}.json", slim)

    # Trades, waiver claims and free-agent adds, by week.
    txns = []
    for wk in range(1, upto + 1):
        for t in get(f"/league/{league_id}/transactions/{wk}") or []:
            if t.get("status") != "complete":
                continue
            txns.append({k: t.get(k) for k in ("transaction_id", "type", "leg", "status_updated", "created",
                                                "roster_ids", "adds", "drops", "draft_picks", "waiver_budget",
                                                "settings")})
            player_ids.update((t.get("adds") or {}).keys())
            player_ids.update((t.get("drops") or {}).keys())
    save(out / "transactions.json", sorted(txns, key=lambda t: (t["leg"] or 0, t["status_updated"] or 0)))

    # The draft.
    drafts = get(f"/league/{league_id}/drafts") or []
    picks = []
    for dr in drafts:
        for p in get(f"/draft/{dr['draft_id']}/picks") or []:
            picks.append({k: p.get(k) for k in ("round", "pick_no", "draft_slot", "roster_id", "picked_by", "player_id", "is_keeper")})
            player_ids.add(p.get("player_id"))
    save(out / "drafts.json", [{k: d.get(k) for k in ("draft_id", "type", "status", "season", "settings", "slot_to_roster_id")} for d in drafts])
    save(out / "draft_picks.json", picks)

    # Names and positions for every player we mention (the full list is ~15MB, so keep only ours).
    allp = get("/players/nfl") or {}
    players = {}
    for pid in sorted(p for p in player_ids if p):
        p = allp.get(pid)
        if p:
            name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
            if p.get("position") == "DEF":
                name = f"{p.get('team')} D/ST"
            players[pid] = {"name": name, "pos": p.get("position"), "team": p.get("team"),
                            "fpos": p.get("fantasy_positions") or [p.get("position")]}
    save(out / "players.json", players)

    # Auto-subs: rewrite each played week's matchups with Sleeper's sub rule applied.
    max_subs = int((league.get("settings") or {}).get("max_subs") or 0)
    if max_subs:
        sc = league.get("scoring_settings") or {}
        key = "pts_ppr" if sc.get("rec", 1) >= 1 else ("pts_half_ppr" if sc.get("rec", 1) >= 0.5 else "pts_std")
        slots = [p for p in league.get("roster_positions", []) if p not in ("BN", "IR", "TAXI")]
        now = datetime.now(timezone.utc)
        rosters_now = json.loads((out / "rosters.json").read_text())
        processed = max(r["settings"]["wins"] + r["settings"]["losses"] + r["settings"]["ties"] for r in rosters_now)
        official = {r["roster_id"]: (r["settings"].get("fpts") or 0) + (r["settings"].get("fpts_decimal") or 0) / 100
                    for r in rosters_now}
        feed_tot = {}
        pending = {}  # roster -> list of (week, sub) the rule would make in processed weeks
        for wk in range(1, min(current, upto) + 1):
            f = out / f"matchups_wk{wk:02d}.json"
            if not f.exists():
                continue
            ms = json.loads(f.read_text())
            if not any((m.get("points") or 0) > 0 for m in ms):
                continue
            if wk <= processed:
                for m in ms:
                    feed_tot[m["roster_id"]] = feed_tot.get(m["roster_id"], 0) + (m.get("points") or 0)
            played, proj = week_stats(season, wk, key)
            if played is None:
                continue
            trial = json.loads(json.dumps(ms))
            week_done = wk < current or (now.weekday() == 1 and now.hour >= 5) or now.weekday() == 2
            apply_autosubs(trial, played, proj, slots, allp, max_subs, week_done)
            if wk > processed:
                # Sleeper hasn't processed this week yet; its feed lags the app, so apply the rule.
                if any(m.get("autosubs") for m in trial):
                    save(f, trial)
                    print(f"Week {wk}: applied auto-subs {[(m['roster_id'], m['autosubs']) for m in trial if m.get('autosubs')]}")
            else:
                for m in trial:
                    if m.get("autosubs"):
                        pending.setdefault(m["roster_id"], []).append((wk, m))
        # Processed weeks: only keep a sub when Sleeper's official points-for includes it.
        for rid, cands in pending.items():
            gap = round(official.get(rid, 0) - feed_tot.get(rid, 0), 2)
            if gap <= 0.005:
                continue
            chosen = [c for c in cands if abs(sum(z["pts"] for z in c[1]["autosubs"]) - gap) < 0.02][:1] or \
                     (cands if abs(sum(z["pts"] for c in cands for z in c[1]["autosubs"]) - gap) < 0.02 else [])
            for wk, mm in chosen:
                f = out / f"matchups_wk{wk:02d}.json"
                ms = json.loads(f.read_text())
                ms = [mm if m["roster_id"] == rid else m for m in ms]
                save(f, ms)
                print(f"Week {wk}: roster {rid} auto-sub confirmed by Sleeper's points-for (+{gap})")
            if not chosen:
                print(f"Roster {rid}: points-for differs from the feed by {gap} and no auto-sub explains it")

    # Live week: projections for players still to play (used by the Monday snapshot).
    live_wk = current if int(state.get("season", 0)) == season and state.get("season_type") == "regular" else 0
    for old in out.glob("projections_wk*.json"):
        old.unlink()
    if live_wk:
        sc = league.get("scoring_settings") or {}
        rec = sc.get("rec", 1)
        key = "pts_ppr" if rec >= 1 else ("pts_half_ppr" if rec >= 0.5 else "pts_std")
        proj = {}
        try:
            data = get(f"/projections/nfl/{season}/{live_wk}?season_type=regular"
                       "&position[]=QB&position[]=RB&position[]=WR&position[]=TE&position[]=K&position[]=DEF",
                       base="https://api.sleeper.app")
            rows = data if isinstance(data, list) else [dict(player_id=k, stats=v) for k, v in (data or {}).items()]
            games_info = {}
            for r in rows:
                st = r.get("stats") or {}
                if r.get("player_id") and st.get(key) is not None:
                    proj[str(r["player_id"])] = round(float(st[key]), 2)
                    if r.get("game_id") or r.get("date") or r.get("opponent"):
                        games_info[str(r["player_id"])] = {k: r.get(k) for k in ("game_id", "date", "opponent", "team")}
        except Exception as e:  # noqa: BLE001
            print(f"Projections unavailable: {e}")
            games_info = {}
        # who has already played this week (any recorded game stats)
        played = []
        try:
            data = get(f"/stats/nfl/{season}/{live_wk}?season_type=regular", base="https://api.sleeper.app")
            rows = data if isinstance(data, list) else [dict(player_id=k, stats=v) for k, v in (data or {}).items()]
            for r in rows:
                st = r.get("stats") or {}
                if r.get("player_id") and (st.get("gp") or st.get("gms_active") or st.get("off_snp") or st.get(key)):
                    played.append(str(r["player_id"]))
        except Exception as e:  # noqa: BLE001
            print(f"Week stats unavailable: {e}")
            played = None
        if proj:
            save(out / f"projections_wk{live_wk:02d}.json", {"week": live_wk, "scoring": key, "proj": proj,
                                                             "games": games_info, "played": played,
                                                             "pulled_at": datetime.now(timezone.utc).isoformat()})
            print(f"Saved {len(proj)} projections for week {live_wk}")

    # League image and team photos (team photo first, then the manager's own avatar).
    img_dir = out / "img"
    img_dir.mkdir(exist_ok=True)
    images = {"league": None, "users": {}}
    if league.get("avatar"):
        images["league"] = fetch_image(f"https://sleepercdn.com/avatars/{league['avatar']}", img_dir / "league")
    for u in json.loads((out / "users.json").read_text()):
        team_img = (u.get("metadata") or {}).get("avatar")
        av = u.get("avatar")
        urls = [team_img] if team_img else []
        if av and not str(av).startswith("nfl_"):
            urls.append(f"https://sleepercdn.com/avatars/{av}")
        for url in urls:
            got = fetch_image(url, img_dir / f"user_{u['user_id']}")
            if got:
                images["users"][u["user_id"]] = got
                break
    save(out / "images.json", images)
    # Which weeks are finished? Sleeper only updates win/loss records a day or so
    # after Monday night. The Action runs Tuesday 4pm Sydney (all games done), so
    # on a Tuesday/Wednesday (UTC) run the current week counts as final once every
    # team has a score. Never go backwards from an earlier run.
    rosters = json.loads((out / "rosters.json").read_text())
    done = max(r["settings"]["wins"] + r["settings"]["losses"] + r["settings"]["ties"] for r in rosters)
    meta_path = out / "meta.json"
    prev = json.loads(meta_path.read_text()).get("final_through", 0) if meta_path.exists() else 0
    final = max(done, prev)
    wk_file = out / f"matchups_wk{current:02d}.json"
    now = datetime.now(timezone.utc)
    # Monday night games finish by about 04:30 UTC Tuesday, so only then.
    if current and wk_file.exists() and ((now.weekday() == 1 and now.hour >= 5) or now.weekday() == 2):
        pts = [m["points"] or 0 for m in json.loads(wk_file.read_text())]
        if pts and all(p > 0 for p in pts):
            final = max(final, current)
    save(meta_path, {"final_through": final})
    print(f"Pulled {league.get('name')} {season}: weeks 1-{upto}, final through week {final}, status {league.get('status')}")


if __name__ == "__main__":
    main()
