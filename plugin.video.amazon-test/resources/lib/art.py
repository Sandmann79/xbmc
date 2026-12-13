#!/usr/bin/env python
# -*- coding: utf-8 -*-

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import threading
import time
from urllib.parse import quote_plus

from .common import Globals, Settings, get_user_lang
from .logging import Log
from .network import getURL
from .configs import getConfig, writeConfig

_tvdb_token_lock = threading.Lock()


class Artwork:
    def __init__(self):
        self._g = Globals()
        self._s = Settings()

    def getTVDBImages(self, title, year=None, tvdb_id=None):
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json'}
        art_ids = {1: 'banner', 2: 'poster', 3: 'fanart', 6: 'banner', 7: 'poster', 8: 'fanart'}
        artwork = {}
        data = {}
        season_ids = {-1: {}}

        def _gen_token():
            resp = getURL('https://api4.thetvdb.com/v4/login', headers=headers, postdata=json.dumps({'apikey': self._g.tvdb}))
            if isinstance(resp, dict) and resp.get('status') == 'success' and isinstance(resp.get('data'), dict):
                Log('TVDB Token updated successful')
                token = resp['data']
                token['time'] = time.time() + (86400 * 30)  # 30 days in the future
                writeConfig('tvdb_token', json.dumps(token))
                return token
            Log('TVDB Token update failed')
            return {}

        Log(f'searching fanart for {title.upper()} at thetvdb.com')
        splitter = [' - ', ': ', ', ']

        with _tvdb_token_lock:
            try:
                token = json.loads(getConfig('tvdb_token', '{}'))
            except (ValueError, TypeError):
                token = {}
            if not isinstance(token, dict) or token.get('token') is None or token.get('time', 0) < time.time():
                token = _gen_token()
        if not isinstance(token, dict) or token.get('token') is None:
            return artwork
        headers.update({'Authorization': 'Bearer ' + token['token']})

        while not tvdb_id and title:
            str_year = '&year=' + str(year) if year else ''
            tv = quote_plus(title.encode('utf-8'))
            resp = getURL(f'https://api4.thetvdb.com/v4/search?query={tv}{str_year}&type=series', silent=True, headers=headers)
            results = resp.get('data') if isinstance(resp, dict) else None
            if not results:
                if year:
                    year = 0
                else:
                    oldtitle = title
                    for splitchar in splitter:
                        if title.count(splitchar):
                            title = title.split(splitchar)[0]
                            break
                    if title == oldtitle:
                        break
            else:
                data = results[0] if isinstance(results[0], dict) else {}
                tvdb_id = data.get('tvdb_id')
                if not tvdb_id:
                    break

        if not tvdb_id:
            return artwork

        resp = getURL(f'https://api4.thetvdb.com/v4/series/{tvdb_id}/extended', silent=True, headers=headers)
        result = resp.get('data') if isinstance(resp, dict) else None
        if not isinstance(result, dict):
            return artwork

        languages = [get_user_lang(iso6392=True), 'eng', data.get('primary_language')]

        for season in result.get('seasons') or []:
            if 'id' in season and 'number' in season:
                season_ids[season['id']] = season['number']

        for art in result.get('artworks') or []:
            if art.get('seasonId', -1) in season_ids and art.get('type') in art_ids:
                s = season_ids[art['seasonId']] if art['type'] > 5 else -1
                if artwork.get(s) is None:
                    artwork[s] = {}
                if art.get('language') in languages:
                    art_key = art_ids[art['type']]
                    best = artwork[s].get(art_key, art)
                    idx = languages.index(art['language'])
                    if 'idx' in best:
                        art_h = art.get('height') or 0
                        best_h = best.get('height') or 0
                        art_s = art.get('score') or 0
                        best_s = best.get('score') or 0
                        if idx < best['idx'] or (art_h > best_h and idx == best['idx']) or (art_h == best_h and idx == best['idx'] and art_s > best_s):
                            best = art
                    if 'idx' not in best:
                        best = dict(best)
                        best['idx'] = idx
                        artwork[s][art_key] = best

        for s, v in artwork.items():
            for a in list(v.keys()):
                img = artwork[s][a].get('image')
                if img:
                    artwork[s][a] = img
                else:
                    del artwork[s][a]
        if isinstance(data.get('overviews'), dict):
            matching_langs = [l for l in languages if l in data['overviews']]
            if matching_langs:
                if -1 not in artwork:
                    artwork[-1] = {}
                artwork[-1]['plot'] = data['overviews'][matching_langs[0]]
        return artwork

    def getTMDBImages(self, title, content='movie', year=None, season=0):
        Log(f'searching fanart for {title.upper()} at tmdb.com')
        tmdb_id = None
        splitter = [' - ', ': ', ', ']
        TMDB_URL = 'https://image.tmdb.org/t/p/original'
        titleorg = title
        headers = {'accept': 'application/json', 'Accept-Encoding': ''}
        lang = get_user_lang().replace('_', '-')
        artwork = {season: {}, -1: {}}

        while not tmdb_id and title:
            str_year = f'&primary_release_year={year}' if year else ''
            movie = quote_plus(title.encode('utf-8'))
            data = getURL(f'https://api.themoviedb.org/3/search/{content}?api_key={self._g.tmdb}&language={lang}&query={movie}{str_year}', silent=True, headers=headers)
            if not isinstance(data, dict):
                break

            if data.get('total_results', 0) > 0 and data.get('results'):
                result = data['results'][0]
                tmdb_id = result.get('id')
                dic = season
                if result.get('backdrop_path'):
                    artwork[dic]['fanart'] = TMDB_URL + result['backdrop_path']
                if season > 0 and tmdb_id:
                    sdata = getURL(f'https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season}/images?'
                                   f'api_key={self._g.tmdb}&include_image_language={lang.split("-")[0]}%2Cen', silent=True, headers=headers)
                    pos = sdata.get('posters', []) if isinstance(sdata, dict) else []
                    if pos:
                        f_lang = pos[0].get('iso_639_1')
                        best = {}
                        for p in pos:
                            if p.get('height', 0) >= best.get('height', 0) and p.get('vote_average', 0) > best.get('vote_average', -1) and f_lang == p.get('iso_639_1'):
                                best = p
                        if best.get('file_path'):
                            artwork[dic]['poster'] = TMDB_URL + best['file_path']
                            dic = -1
                if result.get('poster_path'):
                    artwork[dic]['poster'] = TMDB_URL + result['poster_path']
                if result.get('overview') and content == 'tv':
                    artwork[-1]['plot'] = result['overview']
            else:
                oldtitle = title
                for splitchar in splitter:
                    if title.count(splitchar):
                        title = title.split(splitchar)[0]
                        break
                if title == oldtitle:
                    if year:
                        year = 0
                        title = titleorg
                    else:
                        break
        return artwork


class ArtCoordinator:
    """Koordiniert Hintergrund-Artwork- und Metadaten-Downloads im Service-Prozess."""

    def __init__(self, settings=None, monitor=None):
        self._g = Globals()
        self._s = settings if settings is not None else Settings()
        self._monitor = monitor if monitor is not None else self._g.monitor
        self._wake_lock = threading.Lock()
        self._provider_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._pending_mids = []
        self._worker_thread = None

    def _should_stop(self):
        if self._stop_event.is_set():
            return True
        try:
            return bool(self._monitor and self._monitor.abortRequested())
        except Exception:
            return False

    def start(self):
        self._stop_event.clear()
        self._wake_event.set()
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
            self._worker_thread.start()

    def stop(self):
        self._stop_event.set()
        self._wake_event.set()

    def join(self, timeout=5):
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)

    def on_settings_changed(self):
        self._s.reset()

    def wake(self, market_id=''):
        if market_id:
            with self._wake_lock:
                if market_id not in self._pending_mids:
                    self._pending_mids.append(market_id)
        self._wake_event.set()

    def _ensure_provider(self, market_id=None):
        with self._provider_lock:
            from .users import loadUsers, loadUser
            from .android_api import PrimeVideo

            users = loadUsers()
            user = None
            if market_id:
                active_name = self._s.login_acc
                for u in users:
                    if u.get('mid') == market_id and u.get('name') == active_name:
                        user = u
                        break
                if user is None:
                    for u in users:
                        if u.get('mid') == market_id:
                            user = u
                            break
            if user is None:
                loaded = loadUser(cachedUsers=users)
                if isinstance(loaded, dict) and loaded.get('mid'):
                    user = loaded

            if user and user.get('mid'):
                self._g._globals['MarketID'] = user['mid']
                self._g._globals['BaseUrl'] = user.get('baseurl', self._g._globals.get('BaseUrl', ''))
                self._g._globals['ATVUrl'] = user.get('atvurl', self._g._globals.get('ATVUrl', ''))
                self._g._globals['UsePrimeVideo'] = user.get('pv', self._g._globals.get('UsePrimeVideo', False))
                self._g._globals['deviceID'] = user.get('deviceid', self._g._globals.get('deviceID', ''))
            elif market_id:
                self._g._globals['MarketID'] = market_id

            if not self._g._globals.get('MarketID'):
                return None

            pv = PrimeVideo(self._g, self._s)
            pv.configure_runtime(lang=(user or {}).get('lang'))
            return pv

    def _claim_missing_batch(self, pv, market_id, limit=6):
        query = (
            'SELECT asins, title, year, content, info FROM miss WHERE market_id = ? '
            "ORDER BY CASE WHEN content LIKE 'meta:%' THEN 1 ELSE 0 END LIMIT ?"
            if self._s.preload_seasons
            else "SELECT asins, title, year, content, info FROM miss WHERE market_id = ? AND content NOT LIKE 'meta:%' LIMIT ?"
        )
        with pv._dbLock:
            rows = pv._db.execute(query, (market_id, limit)).fetchall()
            if rows:
                placeholders = ','.join('?' for _ in rows)
                with pv._db:
                    pv._db.execute(
                        f'DELETE FROM miss WHERE market_id = ? AND asins IN ({placeholders})',
                        [market_id] + [r[0] for r in rows]
                    )
        return rows

    @staticmethod
    def _run_single_row(row, pv):
        try:
            return bool(pv.retrieveArtWork(*row))
        except Exception as exc:
            Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
            return False

    def _drain_once(self):
        with self._wake_lock:
            mids = list(self._pending_mids)
            self._pending_mids.clear()
        if not mids:
            pv = self._ensure_provider()
            if pv is None:
                return False
            mids = [self._g.MarketID]

        did_update = False
        for mid in mids:
            if self._should_stop():
                break
            pv = self._ensure_provider(mid)
            if pv is None:
                continue
            while not self._should_stop():
                rows = self._claim_missing_batch(pv, mid, limit=6)
                if not rows:
                    break
                if len(rows) == 1:
                    if self._run_single_row(rows[0], pv):
                        did_update = True
                else:
                    with ThreadPoolExecutor(max_workers=min(3, len(rows))) as executor:
                        futures = [executor.submit(self._run_single_row, row, pv) for row in rows]
                        for fut in as_completed(futures):
                            if self._should_stop():
                                break
                            try:
                                if fut.result():
                                    did_update = True
                            except Exception as exc:
                                Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
        return did_update

    def _worker_loop(self):
        while not self._should_stop():
            self._wake_event.wait()
            self._wake_event.clear()
            if self._should_stop():
                break
            try:
                if self._drain_once() and not self._should_stop():
                    pv = self._ensure_provider()
                    if pv is not None:
                        pv._refresh_container()
            except Exception as exc:
                Log(f'ArtCoordinator worker loop error: {exc}', Log.WARNING)

