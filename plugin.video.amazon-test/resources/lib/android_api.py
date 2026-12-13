#!/usr/bin/env python
# -*- coding: utf-8 -*-
import re
import time
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Lock
from urllib.parse import quote_plus, urlencode, parse_qs
from urllib.request import ProxyHandler, Request, build_opener

import xbmcgui, xbmc, xbmcplugin

from .singleton import Singleton
from .common import findKey, MechanizeLogin, get_key
from .db import init_dbs, SQLiteVideoData
from .logging import LogJSON, Log
from .ages import AgeRestrictions
from .network import getURL, LocaleSelector
from .login import refreshToken
from .itemlisting import addDir, addVideo, setContentAndView
from .users import loadUsers, loadUser, updateUser
from .configs import getConfig, writeConfig
from .l10n import getString, datetimeParser
from .export import SetupLibrary

_META_TTL = 14 * 86400
_META_ATF_FRESH = 3600
_META_BACKOFF = 300
_META_TYPES = frozenset(('movie', 'season', 'seasonslist', 'tvshow', 'series', 'episode'))


class PrimeVideo(Singleton):
    """ Wrangler of all things Amazon.(com|co.uk|de|jp) """

    def __init__(self, globalsInstance, settingsInstance):
        self._g = globalsInstance
        self._s = settingsInstance
        self._initialiseDB()
        self._createDB(self._art_tbl)
        self.days_since_epoch = lambda: int(time.time() / 86400)
        self.prime = ''
        self.def_ps = 20
        self.def_dtid = self._g.dtid_android
        self._series_locks_guard = Lock()
        self._series_locks = {}
        self._meta_batch_lock = Lock()
        self._meta_pending_rows = []
        self._meta_queued_asins = None
        self._meta_retry_backoff = {}
        self.lang = ''
        self._active_did = ''
        self.defparam = ''
        self.configure_runtime()

    def configure_runtime(self, lang=None):
        new_lang = lang if lang else loadUser('lang')
        new_did = self._g.deviceID
        cur_mid = self._g.MarketID
        if cur_mid and cur_mid != getattr(self, '_vd_mid', None):
            self._videodata = SQLiteVideoData(self._db, self._dbLock, cur_mid)
            self._vd_mid = cur_mid
        if new_lang == self.lang and new_did == self._active_did and self.defparam:
            return
        self.lang = new_lang
        self._active_did = new_did
        self.defparam = f'deviceTypeID={self.def_dtid}' \
                        '&firmware=fmw:22-app:3.0.351.3955' \
                        '&softwareVersion=351' \
                        '&priorityLevel=2' \
                        '&format=json' \
                        '&featureScheme=mobile-android-features-v13-hdr' \
                        f'&deviceID={new_did}' \
                        '&version=1' \
                        '&screenWidth=sw1600dp' \
                        f'&osLocale={new_lang}&uxLocale={new_lang}' \
                        '&supportsPKMZ=false' \
                        '&isLiveEventsV2OverrideEnabled=true' \
                        '&swiftPriorityLevel=critical' \
                        '&supportsCategories=true'

    def BrowseRoot(self):
        cm_wl = [(getString(30185) % 'Watchlist', f'RunPlugin({self._g.pluginid}?mode=getPage&url={self._g.watchlist}&export=1)')]
        cm_lb = [(getString(30185) % getString(30100), f'RunPlugin({self._g.pluginid}?mode=getPage&url={self._g.library}&export=1)')]
        if self._s.multiuser and 1 < len(loadUsers()):
            addDir(getString(30134).format(loadUser('name')), 'switchUser', '', cm=self._g.CONTEXTMENU_MULTIUSER)
        if self._s.profiles:
            prof = self._loadActiveProfile()
            if prof is None:
                act, profiles = self.getProfiles()
                if act is not False:
                    prof = {'name': profiles[act][0], 'id': profiles[act][1], 'thumb': profiles[act][2]}
            if prof:
                addDir(prof['name'], 'switchProfile', '', thumb=prof.get('thumb'))
        addDir('Watchlist', 'getPage', self._g.watchlist, cm=cm_wl)
        self.getPage(root=True)
        addDir(getString(30100), 'getPage', self._g.library, cm=cm_lb)
        addDir('Genres', 'getPage', 'find')
        addDir(getString(30108), 'Search', '')
        xbmcplugin.endOfDirectory(self._g.pluginhandle, updateListing=False)

    @staticmethod
    def getFilter(resp):
        flt = {'filter_dict': {}, 'text': getString(30289)}
        filters = findKey('filters', resp)
        if len(filters) > 0 and 'refineCollection' in filters[0]:
            filters = filters[0]['refineCollection']
        if len(filters) == 0 and 'categoryGroups' in resp:
            filters = [c for i in resp['categoryGroups'] for c in i.get('categories', [])]
            flt['text'] = getString(30290)

        for item in filters:
            if 'text' in item and item['text'] is not None:
                d = findKey('parameters', item)
                d['swiftId'] = item['id']
                flt['filter_dict'][item['text']] = d
                if item.get('currentlyApplied') or item.get('isSelected'):
                    flt['current'] = item['text']
        return flt

    def addCtxMenu(self, il, wl, pgmod=1):
        cm = []
        ct = il['contentType']
        page = pgmod if self._s.disptvshow and ct in 'season' else 0
        if ct in 'season' and not self._s.disptvshow and pgmod == 1:
            u = urlencode({'mode': 'getPage', 'url': 'details', 'page': '-1', 'opt': 'itemId=' + il['asins']})
            cm.append((getString(30182), f'Container.Update({self._g.pluginid}?{u})'))
        if ct in ['movie', 'episode', 'season', 'event']:
            wlmode = 1 if wl else 0
            cm.append((getString(wlmode + 30180) % getString(self._g.langID[ct] - page),
                       f"RunPlugin({self._g.pluginid}?mode=editWatchList&url={il['asins']}&opt={wlmode})"))
        if ct in ['movie', 'season']:
            cm.append((getString(30185) % getString(self._g.langID[ct] - page),
                       f"RunPlugin({self._g.pluginid}?mode=getPage&&url=details&opt=itemId%3D{il['asins']}{'&page=-1' if page else ''}&export=1)"))
            cm.append((getString(30186), 'UpdateLibrary(video)'))
        return cm

    def getPage(self, page='home', params='&pageType=home&pageId=home', pagenr=1, root=False, export=0, silent=False):
        url_path = ['', '/cdp/mobile/getDataByTransform/v1/', '/cdp/switchblade/android/getDataByJvmTransform/v1/']
        url_dict = {'home': {'p': 2, 'js': 'dv-android/landing/initial/v1.kt', 'q': ''},
                    'landing': {'p': 2, 'js': 'dv-android/landing/initial/v1.kt', 'q': '&removeFilters=false'},
                    'browse': {'p': 1, 'js': 'dv-android/browse/v2/browseInitial.js', 'q': ''},
                    'detail': {'p': 1, 'js': 'dv-android/detail/v2/user/v2.5.js', 'q': '&capabilities='},
                    'details': {'p': 1, 'js': 'android/atf/v3.jstl', 'q': '&capabilities='},
                    'watchlist': {'p': 1, 'js': 'dv-android/watchlist/watchlistInitial/v3.js', 'q': '&appendTapsData=true'},
                    'library': {'p': 1, 'js': 'dv-android/library/libraryInitial/v2.js', 'q': ''},
                    'find': {'p': 1, 'js': 'dv-android/find/v1.js', 'q': '&pageId=findv2&pageType=home'},
                    'search': {'p': 1, 'js': 'dv-android/search/searchInitial/v3.js', 'q': ''},
                    'profiles': {'p': 2, 'js': 'dv-android/profiles/listPrimeVideoProfiles/v1.kt', 'q': ''}
                    }

        url = ''
        col = None
        if page == 'cache':
            resp = self.loadCache(params)
        else:
            pg = url_dict.get(page, url_dict['home'])
            url = self._g.ATVUrl + url_path[pg['p']] + pg['js']
            params += pg['q']
            params = '&' + params if not params.startswith('&') else params
            query_dict = parse_qs(params)
            url_old = url
            url = url.replace('Initial', 'Next') if 'Initial' in url and int(query_dict.get('startIndex', ['0'])[0]) > 0 else url
            url = url.replace('initial', 'next') if 'initial' in url and 'startIndex' in query_dict else url
            if url != url_old:
                col = self.loadCache(quote_plus(params[1:]))
            resp = getURL(
                f'{url}?{self.defparam}{params}',
                useCookie=MechanizeLogin(True, silent=silent or pagenr == -2),
                headers=self._g.headers_android,
            )
        LogJSON(resp)

        if export:
            SetupLibrary()

        if resp:
            if self.checkError(resp, export, silent=silent or pagenr == -2):
                return
            resp = resp.get('resource', resp)
            if col and 'collections' in resp:
                resp['collections'] = col['col'] + resp['collections']
            flt = self.getFilter(resp)
            if root:
                self._createDB(self._cache_tbl)
                q = self.extendLanding(resp)
                if q:
                    addDir(resp['text'].title(), 'getPage', q['pageType'], opt=urlencode(q))
                for item in resp['navigations']:
                    q = self.filterDict(findKey('parameters', item))
                    addDir(item['text'].title(), 'getPage', 'landing', opt=urlencode(q))
                return

            if page == 'profiles':
                return resp

            if page in ['watchlist', 'library']:
                if 'initial' in url.lower() and 'serviceToken' not in query_dict:
                    if export:
                        Log('Export of watchlist started')
                    for k, v in flt['filter_dict'].items():
                        addDir(k, 'getPage', page, opt=urlencode(v), export=export)
                    if not export:
                        xbmcplugin.endOfDirectory(self._g.pluginhandle)
                    else:
                        Log('Export of watchlist finished')
                        if export == 2:
                            writeConfig('last_wl_export', time.time())
                            xbmc.executebuiltin('UpdateLibrary(video)')
                    return
            else:
                if self._s.show_cats and flt.get('current'):
                    self.writeCache(flt, resp['id'])
                    with self._dbLock:
                        self._cacheDb.commit()
                    addDir(f'[B]{flt["text"]}: {flt["current"]}[/B]', 'getPage', 'cache', opt=quote_plus(resp['id']))

            if page in ('details', 'detail'):
                if pagenr == -2:
                    return resp
                req_item_id = (query_dict.get('itemId') or [''])[0]
                if not export and self._s.preload_seasons:
                    self._ingest_atf_response(resp, request_id=req_item_id, flush=True)
                detail_ids = [
                    req_item_id,
                    resp.get('titleId'),
                    (resp.get('show') or {}).get('titleId'),
                    (resp.get('selectedSeason') or {}).get('titleId'),
                ]
                detail_ids.extend(s.get('titleId') for s in (resp.get('seasons') or []) if isinstance(s, dict))
                detail_ids.extend(e.get('titleId') for e in (resp.get('episodes') or []) if isinstance(e, dict))
                self._begin_meta_batch(detail_ids)
                try:
                    if not export and self._s.preload_seasons:
                        self._queue_missing_details_meta(resp, req_item_id)
                        if pagenr != -1 and 'episodes' in resp:
                            ep_ids = [e.get('titleId') for e in (resp.get('episodes') or []) if isinstance(e, dict) and e.get('titleId')]
                            if ep_ids:
                                with self._meta_batch_lock:
                                    if self._meta_queued_asins is not None:
                                        self._meta_queued_asins.update(ep_ids)
                    if pagenr == -1 and 'seasons' in resp:
                        for item in resp['seasons']:
                            item.update({'contentType': 'seasonslist'})
                            il = self.getInfos(item, resp)
                            cm = self.addCtxMenu(il, page in 'watchlist', 0)
                            addDir(self.formatTitle(il), 'getPage', 'details', il, 'itemId=' + il['asins'], cm=cm, export=export)
                    elif 'episodes' in resp:
                        for item in resp['episodes']:
                            il = self.getInfos(item, resp)
                            cm = self.addCtxMenu(il, page in 'watchlist')
                            if (self._s.hide_trailers and il.get('episode', 0) > 0) or (not self._s.hide_trailers):
                                addVideo(self.formatTitle(il), il['asins'], il, cm=cm, export=export)
                    else:
                        il = self.getInfos(resp)
                        cm = self.addCtxMenu(il, page in 'watchlist')
                        addVideo(self.formatTitle(il), il['asins'], il, cm=cm, export=export)
                finally:
                    self._commit_meta_batch(write=not export and self._s.preload_seasons)
                if not export:
                    setContentAndView(il['contentType'])
                    self.checkMissing()
                return

            if page == 'landing':
                q = self.extendLanding(resp)
                if q:
                    self.getPage(q['pageType'], urlencode(q))
                    return

            if page == 'find' and 'collections' in resp:
                for col in resp['collections']:
                    pt = findKey('pageType', col)
                    if pt == 'genre':
                        resp = col

            if 'filter_dict' in resp:
                for k, v in resp['filter_dict'].items():
                    addDir(k, 'getPage', 'landing', opt=urlencode(v), export=export)
                xbmcplugin.endOfDirectory(self._g.pluginhandle)

            ct = 'files'
            col = findKey('collections', resp)
            if col:
                pgmodel = resp.get('paginationModel')
                pgtype = 'home'
                for item in col:
                    if item.get('headerText') is None:
                        continue
                    title = self.cleanTitle(item['headerText'])
                    prdata = item.get('presentationData', item.get('facetedCarouselData', {}))
                    facetxt = prdata.get('facetText')
                    faceimg = prdata.get('facetImageUrl')
                    if isinstance(item.get('containerMetadata', {}), dict):
                        metatitle = item['containerMetadata'].get('title')
                        facetxt = metatitle if not facetxt and not title else facetxt
                    col_act = item.get('collectionAction')
                    col_lst = item.get('collectionItemList')
                    col_typ = item.get('collectionType')
                    if facetxt is not None:
                        isprime = prdata.get('offerClassification', prdata.get('facetType')) == 'PRIME'
                        isincl = get_key('Entitled', item, 'containerMetadata', 'entitlementCues', 'entitledCarousel') == 'Entitled'
                        if self._s.paycont:
                            if isprime:
                                facetxt = f'[COLOR {self._s.primecol}]{facetxt}[/COLOR]'
                            if isincl is False:
                                facetxt = f'[COLOR {self._s.paycol}]{facetxt}[/COLOR]'
                        title = facetxt + ' - ' + title if title else facetxt
                    # faceimg = item.get('presentationData', {}).get('facetImages', {}).get('UNFOCUSED', {}).get('url')
                    if col_act:
                        q = self.filterDict(findKey('parameters', col_act))
                        addDir(title, 'getPage', col_act['type'], opt=urlencode(q), thumb=faceimg)
                    elif col_lst and 'heroCarousel' not in col_typ:
                        self.writeCache(item)
                        addDir(title, 'getPage', 'cache', opt=quote_plus(item['collectionId']), thumb=faceimg)
                with self._dbLock:
                    self._cacheDb.commit()
            else:
                titles = resp['titles'][0] if 'titles' in resp and len(resp.get('titles', {})) > 0 else resp
                col = titles.get('collectionItemList', [])
                pgmodel = titles.get('paginationModel')
                pgtype = page
                asinlist = []
                col_ids = [
                    m.get('id', m.get('titleId', ''))
                    for item in col
                    for m in [item.get('model') or {}]
                    if m.get('id') or m.get('titleId')
                ]
                self._begin_meta_batch(col_ids)
                try:
                    for item in col:
                        model = item['model']
                        la = model['linkAction']
                        if item['type'] in ['textLink', 'imageTextLink', 'imageLink'] or la['type'] in ['landing']:
                            q = findKey('parameters', la)
                            q = self.filterDict(q) if q else {}
                            text = model.get('text', model.get('accessibilityDescription'))
                            thumb = model.get('imageUrl', None)
                            addDir(text, 'getPage', la['type'], opt=urlencode(q), thumb=thumb)
                        else:
                            il = self.getInfos(model)
                            cm = self.addCtxMenu(il, page in 'watchlist')
                            ct = il['contentType']
                            if ct in ['movie', 'episode', 'live', 'videos', 'event']:
                                addVideo(self.formatTitle(il), il['asins'], il, cm=cm, export=export)
                            else:
                                pgnr = -1 if self._s.disptvshow and ct in 'season' else 1
                                if not il['asins'] in asinlist:
                                    asinlist.append(il['asins'])
                                    addDir(self.formatTitle(il), 'getPage', 'details', infoLabels=il, opt='itemId=' + il['asins'], cm=cm, page=pgnr, export=export)
                finally:
                    self._commit_meta_batch(write=not export and self._s.preload_seasons)

            if pgmodel:
                nextp = findKey('parameters', pgmodel)
                if 'startIndex' not in nextp:
                    nextp['startIndex'] = pgmodel['startIndex']
                    nextp['swiftId'] = pgmodel['id']
                nextp['pageSize'] = self.def_ps
                pagenr += 1
                pgtype = 'browse' if page == 'cache' else nextp.get('pageType', pgtype)
                addDir(f' --= {getString(30111) % pagenr} =--', 'getPage', pgtype, opt=urlencode(nextp), page=pagenr, export=export, thumb=self._g.NextIcon)

            if not export:
                setContentAndView(ct)
                self.checkMissing()
        return

    def checkError(self, resp, export, silent=False):
        meta = resp.get('metadata', {})
        if 'errorId' not in meta:
            return False
        if not export and not silent:
            self._g.dialog.notification(self._g.__plugin__, getString(30127), xbmcgui.NOTIFICATION_INFO)
            exit()
        return True

    def extendLanding(self, resp):
        pgmodel = resp.get('paginationModel')
        if pgmodel:
            q = findKey('parameters', pgmodel)
            q['swiftId'] = pgmodel['id']
            q['pageSize'] = self.def_ps
            q['startIndex'] = findKey('startIndex', pgmodel)
            self.writeCache({'col': resp['collections']}, urlencode(q))
            with self._dbLock:
                self._cacheDb.commit()
            return q
        return None

    def formatTitle(self, il):
        name = il['title']
        if il['contentType'] in 'episode':
            if il['episode'] > 0:
                name = f"{il['episode']}. {name}"
        if not il['isPrime'] and self._s.paycont:
            name = f'[COLOR {self._s.paycol}]{name}[/COLOR]'
        return name

    def writeCache(self, content, cont_id=None):
        cont_id = content['collectionId'] if cont_id is None else cont_id
        with self._dbLock:
            self._cacheDb.execute(
                f'INSERT OR IGNORE INTO {self._cache_tbl} (market_id, id, content) VALUES (?, ?, ?)',
                (self._g.MarketID, quote_plus(cont_id), json.dumps(content))
            )

    def loadCache(self, col_id):
        with self._dbLock:
            result = self._cacheDb.execute(
                f'SELECT content FROM {self._cache_tbl} WHERE market_id = ? AND id = ?',
                (self._g.MarketID, col_id)
            ).fetchone()
        if result and len(result) > 0:
            return json.loads(result[0])
        return {}

    def Search(self, searchString):
        self.getPage('search', f'phrase={quote_plus(searchString)}')

    def editWatchList(self, asin, remove):
        act = 'RemoveTitleFromList' if remove > 0 else 'AddTitleToList'
        params = f'titleId={asin}'
        url = f'{self._g.ATVUrl}/cdp/discovery/{act}'
        resp = getURL(f'{url}?{self.defparam}&{params}', useCookie=MechanizeLogin(True))['message']
        msg = resp['body']['message']
        Log(msg)
        if resp.get('statusCode', '') == 'SUCCESS':
            if remove:
                cPath = xbmc.getInfoLabel('Container.FolderPath')
                xbmc.executebuiltin(f'Container.Update("{cPath}", replace)')
        else:
            self._g.dialog.notification(self._g.__plugin__, msg, xbmcgui.NOTIFICATION_ERROR)

    def _createDB(self, table):
        if table == self._cache_tbl:
            with self._dbLock:
                with self._cacheDb:
                    self._cacheDb.execute(
                        f'DELETE FROM {self._cache_tbl} WHERE market_id = ?',
                        (self._g.MarketID,)
                    )

    def _initialiseDB(self):
        self._cache_tbl = 'cache'
        self._art_tbl = 'art'
        self._cacheDb, self._db, self._dbLock = init_dbs(self._g.DATA_PATH, self._g.MarketID)
        self._videodata = SQLiteVideoData(self._db, self._dbLock, self._g.MarketID)
        self._vd_mid = self._g.MarketID

    @staticmethod
    def _parse_release_date(reldate):
        if not reldate:
            return None, None
        try:
            ts_ms = int(reldate)
        except (TypeError, ValueError):
            return None, None
        if ts_ms == 0:
            return None, None
        try:
            dt = datetime(1970, 1, 1) + timedelta(milliseconds=ts_ms)
            if 1880 <= dt.year <= 2100:
                return dt.strftime('%Y-%m-%d'), dt.year
        except (OverflowError, OSError, ValueError):
            pass
        return None, None

    @staticmethod
    def _split_csv(value):
        if isinstance(value, (list, tuple)):
            return [str(v).strip() for v in value if str(v).strip()]
        if not value:
            return []
        return [part.strip() for part in str(value).split(',') if part.strip()]

    @staticmethod
    def _pick_compact_gti(aliases, fallback=''):
        for a in aliases or ():
            if isinstance(a, str) and a and not a.startswith('amzn1.'):
                return a
        return fallback

    def _resolve_videodata_entry(self, item_id):
        if not item_id:
            return None, None
        urn2gti = self._videodata['urn2gti']
        for candidate in str(item_id).split(','):
            cand = candidate.strip()
            if not cand:
                continue
            if cand in self._videodata:
                return cand, self._videodata[cand]
            mapped = urn2gti.get(cand)
            if mapped and mapped in self._videodata:
                return mapped, self._videodata[mapped]
        return None, None

    def _resolve_canonical_gti(self, aliases, preferred=''):
        candidates = []
        seen = set()
        for c in [preferred] + list(aliases or ()):
            if isinstance(c, str) and c and c not in seen:
                seen.add(c)
                candidates.append(c)
        urn2gti = self._videodata['urn2gti']
        for c in candidates:
            if c in self._videodata:
                return c
        for c in candidates:
            mapped = urn2gti.get(c)
            if mapped and mapped in self._videodata:
                return mapped
        return candidates[0] if candidates else ''

    @staticmethod
    def _is_videodata_enriched(vd, content_type='', require_v25=True):
        if not isinstance(vd, dict):
            return False
        meta = vd.get('metadata')
        if not isinstance(meta, dict):
            return False
        vmd = meta.get('videometa') or {}
        now = time.time()
        ts_key = 'enriched_at' if require_v25 else 'atf_at'
        ts = meta.get(ts_key) or meta.get('enriched_at') or 0
        if ts and (now - ts) < _META_TTL:
            if content_type in ('season', 'seasonslist') and 'children' not in vd and not meta.get('enriched_at'):
                return False
            return True
        if (content_type != 'season' or 'children' in vd) and vmd.get('genre') and vmd.get('cast') and vmd.get('rating') and vmd.get('plot'):
            return True
        return False

    def _begin_meta_batch(self, item_ids):
        self._videodata.sync_if_changed()
        urn2gti = self._videodata['urn2gti']
        preload_keys = set()
        for raw_id in item_ids or ():
            if not raw_id:
                continue
            for part in str(raw_id).split(','):
                p = part.strip()
                if p:
                    preload_keys.add(p)
                    mapped = urn2gti.get(p)
                    if mapped:
                        preload_keys.add(mapped)
        if preload_keys:
            self._videodata.preload(preload_keys)
            parent_keys = set()
            for k in list(preload_keys):
                entry = self._videodata.get(k)
                if isinstance(entry, dict) and entry.get('parent'):
                    parent_keys.add(entry['parent'])
            if parent_keys:
                self._videodata.preload(parent_keys)
                grandparent_keys = set()
                for pk in list(parent_keys):
                    p_entry = self._videodata.get(pk)
                    if isinstance(p_entry, dict) and p_entry.get('parent'):
                        grandparent_keys.add(p_entry['parent'])
                if grandparent_keys:
                    self._videodata.preload(grandparent_keys)

        with self._dbLock:
            existing_miss = {
                row[0]
                for row in self._db.execute(
                    'SELECT asins FROM miss WHERE market_id = ?',
                    (self._g.MarketID,)
                ).fetchall()
            }
        with self._meta_batch_lock:
            self._meta_pending_rows = []
            self._meta_queued_asins = existing_miss

    def _queue_meta_item(self, asins, title, year, content_type):
        if not asins or not self._s.preload_seasons or content_type not in _META_TYPES:
            return
        now = time.monotonic()
        with self._meta_batch_lock:
            backoff_until = self._meta_retry_backoff.get(asins)
            if backoff_until and now < backoff_until:
                return
            if self._meta_queued_asins is not None:
                if asins in self._meta_queued_asins:
                    return
                self._meta_queued_asins.add(asins)
                self._meta_pending_rows.append((
                    self._g.MarketID,
                    asins,
                    title or '',
                    str(year) if year else '',
                    f'meta:{content_type}',
                    '{}',
                ))
                return

        with self._dbLock:
            exists_row = self._db.execute(
                'SELECT 1 FROM miss WHERE market_id = ? AND asins = ? LIMIT 1',
                (self._g.MarketID, asins)
            ).fetchone()
            if not exists_row:
                with self._db:
                    self._db.execute(
                        'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                        (self._g.MarketID, asins, title or '', str(year) if year else '', f'meta:{content_type}', '{}')
                    )

    def _commit_meta_batch(self, write=True):
        with self._meta_batch_lock:
            rows = list(self._meta_pending_rows)
            self._meta_pending_rows = []
            self._meta_queued_asins = None
        if not write or not self._s.preload_seasons or not rows:
            return
        with self._dbLock:
            existing = {
                row[0]
                for row in self._db.execute(
                    'SELECT asins FROM miss WHERE market_id = ?',
                    (self._g.MarketID,)
                ).fetchall()
            }
            to_insert = [r for r in rows if r[1] not in existing]
            if to_insert:
                with self._db:
                    self._db.executemany(
                        'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                        to_insert
                    )

    def _queue_missing_details_meta(self, resp, req_item_id=''):
        if not isinstance(resp, dict) or not self._s.preload_seasons:
            return
        now = time.time()
        if 'selectedSeason' in resp or 'seasons' in resp:
            sel = resp.get('selectedSeason') or {}
            sel_id = sel.get('titleId') or req_item_id
            show_title = self.cleanTitle((resp.get('show') or {}).get('title', '') or sel.get('title', ''))
            if sel_id:
                _, sel_vd = self._resolve_videodata_entry(sel_id)
                sel_retry = ((sel_vd.get('metadata') or {}).get('retry_after') or 0) if isinstance(sel_vd, dict) else 0
                if not self._is_videodata_enriched(sel_vd, 'season', require_v25=True) and sel_retry <= now:
                    self._queue_meta_item(sel_id, show_title, None, 'season')
            if self._s.preload_all_seasons:
                for s in (resp.get('seasons') or []):
                    if not isinstance(s, dict):
                        continue
                    s_id = s.get('titleId')
                    if not s_id or s_id == sel_id:
                        continue
                    _, s_vd = self._resolve_videodata_entry(s_id)
                    s_retry = ((s_vd.get('metadata') or {}).get('retry_after') or 0) if isinstance(s_vd, dict) else 0
                    if not self._is_videodata_enriched(s_vd, 'season', require_v25=True) and s_retry <= now:
                        self._queue_meta_item(s_id, show_title, None, 'season')
        else:
            m_id = resp.get('titleId') or req_item_id
            if m_id:
                _, m_vd = self._resolve_videodata_entry(m_id)
                m_retry = ((m_vd.get('metadata') or {}).get('retry_after') or 0) if isinstance(m_vd, dict) else 0
                if not self._is_videodata_enriched(m_vd, 'movie', require_v25=True) and m_retry <= now:
                    m_title = self.cleanTitle(resp.get('title', ''))
                    _, yr = self._parse_release_date(resp.get('releaseDate'))
                    self._queue_meta_item(m_id, m_title, yr, 'movie')

    def _extract_v25_metadata(self, v25_res):
        if not isinstance(v25_res, dict):
            return None
        hdr = v25_res.get('header') or {}
        hmeta = hdr.get('metadata') or {}
        if not hmeta:
            return None
        details_list = (v25_res.get('moreDetails') or {}).get('details') or []
        details_map = {
            d.get('id'): d.get('value')
            for d in details_list
            if isinstance(d, dict) and d.get('id')
        }
        premiered, year = self._parse_release_date(hmeta.get('releaseDate'))
        genres = self._split_csv(hmeta.get('genres')) or self._split_csv(details_map.get('genres'))
        directors = self._split_csv(details_map.get('directors'))
        cast = self._split_csv(details_map.get('starring'))
        studios = self._split_csv(details_map.get('studios'))
        mat = hmeta.get('maturityRating') if isinstance(hmeta.get('maturityRating'), dict) else {}
        mpaa = (mat.get('displayText') or details_map.get('maturityRating') or '').strip()
        if mpaa.lower() == 'not_checked':
            mpaa = ''
        imdb_rating = hmeta.get('imdbRating')
        cust_rating = hmeta.get('overallCustomerRating')
        rating = None
        votes = None
        try:
            if imdb_rating and float(imdb_rating) > 0:
                rating = float(imdb_rating)
                if hmeta.get('imdbRatingCount'):
                    votes = int(hmeta['imdbRatingCount'])
            elif cust_rating and float(cust_rating) > 0:
                rating = float(cust_rating) * 2.0
                if hmeta.get('totalReviewCount'):
                    votes = int(hmeta['totalReviewCount'])
        except (TypeError, ValueError):
            pass

        artmeta = {}
        poster_raw = hmeta.get('coverImageUrl') or hmeta.get('imageUrl')
        fanart_raw = hmeta.get('heroImageUrl') or hmeta.get('coverImageUrl16x9')
        if poster_raw:
            cleaned = self.cleanIMGurl(poster_raw)
            if cleaned:
                artmeta['thumb'] = cleaned
                artmeta['poster'] = cleaned
        if fanart_raw:
            cleaned = self.cleanIMGurl(fanart_raw)
            if cleaned:
                artmeta['fanart'] = cleaned

        badges = hmeta.get('badges') or {}
        videometa = {}
        ct = (hmeta.get('contentType') or '').lower()
        if ct == 'series':
            ct = 'tvshow'
        if ct:
            videometa['mediatype'] = ct
        if hmeta.get('synopsis'):
            videometa['plot'] = hmeta['synopsis']
        if year:
            videometa['year'] = year
        if premiered:
            videometa['premiered'] = premiered
            videometa['aired'] = premiered
        if hmeta.get('runtimeSeconds'):
            try:
                videometa['duration'] = int(hmeta['runtimeSeconds'])
            except (TypeError, ValueError):
                pass
        if genres:
            videometa['genre'] = genres
        if directors:
            videometa['director'] = directors
        if cast:
            videometa['cast'] = cast
        if studios:
            videometa['studio'] = studios
        if rating is not None:
            videometa['rating'] = rating
        if votes is not None:
            videometa['votes'] = votes
        if mpaa:
            videometa['mpaa'] = mpaa
        if badges:
            if 'adult' in badges:
                videometa['isAdult'] = 1 if badges['adult'] else 0
            if 'dolby51' in badges:
                videometa['audiochannels'] = 6 if badges['dolby51'] else 2
            if 'uhd' in badges:
                videometa['isUHD'] = bool(badges['uhd'])

        return {
            'titleId': hmeta.get('titleId') or '',
            'aliases': list(hmeta.get('titleIdAliases') or []),
            'seriesTitleId': hmeta.get('seriesTitleId') or '',
            'contentType': ct,
            'title': hmeta.get('title') or '',
            'artmeta': artmeta,
            'videometa': videometa,
            'seasons': (hdr.get('seasonSelectorData') or {}).get('seasons') or [],
        }

    def _merge_videodata_item(
        self,
        canonical_gti,
        compact_gti='',
        title='',
        artmeta=None,
        videometa=None,
        aliases=None,
        parent=None,
        children=None,
        siblings=None,
        trailer=None,
        atf_at=None,
        v25_at=None,
        enriched_at=None,
        v25_authoritative=False,
    ):
        if not canonical_gti:
            return None
        with self._dbLock:
            existing = self._videodata.get(canonical_gti)
            entry = deepcopy(existing) if isinstance(existing, dict) else {}

            if title and not entry.get('title'):
                entry['title'] = title
            if parent and not entry.get('parent'):
                entry['parent'] = parent
            if children:
                cur_ch = list(entry.get('children') or [])
                for c in children:
                    if c and c not in cur_ch:
                        cur_ch.append(c)
                entry['children'] = cur_ch
            if siblings:
                cur_sib = list(entry.get('siblings') or [])
                for s in siblings:
                    if s and s != canonical_gti and s not in cur_sib:
                        cur_sib.append(s)
                entry['siblings'] = cur_sib
            if trailer is not None and ('trailer' not in entry or trailer):
                entry['trailer'] = bool(trailer)

            meta = entry.get('metadata')
            if not isinstance(meta, dict):
                meta = {}
                entry['metadata'] = meta
            if compact_gti and not meta.get('compactGTI'):
                meta['compactGTI'] = compact_gti

            ex_art = meta.get('artmeta')
            if not isinstance(ex_art, dict):
                ex_art = {}
                meta['artmeta'] = ex_art
            for k, v in (artmeta or {}).items():
                if v and not ex_art.get(k):
                    ex_art[k] = v

            ex_vmd = meta.get('videometa')
            if not isinstance(ex_vmd, dict):
                ex_vmd = {}
                meta['videometa'] = ex_vmd

            auth_keys = {'genre', 'cast', 'director', 'studio', 'rating', 'votes', 'mpaa', 'duration'} if v25_authoritative else set()
            for k, v in (videometa or {}).items():
                if v in (None, '', [], {}):
                    continue
                if k in auth_keys or k not in ex_vmd or ex_vmd[k] in (None, '', [], {}):
                    ex_vmd[k] = deepcopy(v) if isinstance(v, (dict, list)) else v

            if atf_at and (not meta.get('atf_at') or atf_at > meta['atf_at']):
                meta['atf_at'] = int(atf_at)
            if v25_at and (not meta.get('v25_at') or v25_at > meta['v25_at']):
                meta['v25_at'] = int(v25_at)
            if enriched_at and (not meta.get('enriched_at') or enriched_at > meta['enriched_at']):
                meta['enriched_at'] = int(enriched_at)
            elif meta.get('atf_at') and meta.get('v25_at'):
                derived_enriched = max(int(meta['atf_at']), int(meta['v25_at']))
                if not meta.get('enriched_at') or derived_enriched > meta['enriched_at']:
                    meta['enriched_at'] = derived_enriched
            if meta.get('enriched_at') and 'retry_after' in meta:
                meta.pop('retry_after', None)

            self._videodata[canonical_gti] = entry
            urn2gti = self._videodata['urn2gti']
            for a in aliases or ():
                if isinstance(a, str) and a and a != canonical_gti:
                    urn2gti[a] = canonical_gti
            return entry

    def _build_atf_item_meta(self, src):
        if not isinstance(src, dict):
            return {}, {}, None
        artmeta = self.getMedia(src, {}) or {}
        vmd = {}
        ct = (src.get('contentType') or '').lower()
        if ct == 'series':
            ct = 'tvshow'
        if ct:
            vmd['mediatype'] = ct
        if src.get('synopsis'):
            vmd['plot'] = src['synopsis']
        premiered, year = self._parse_release_date(src.get('publicReleaseDate', src.get('releaseDate')))
        if year:
            vmd['year'] = year
        if premiered:
            vmd['premiered'] = premiered
            vmd['aired'] = premiered
        dur = src.get('runtimeSeconds')
        if not dur and src.get('runtimeMillis'):
            dur = int(src['runtimeMillis'] / 1000)
        if not dur and src.get('playbackActions'):
            try:
                dur = src['playbackActions'][0].get('userPlaybackMetadata', {}).get('runtimeSeconds')
            except Exception:
                dur = None
        if dur:
            try:
                vmd['duration'] = int(dur)
            except (TypeError, ValueError):
                pass
        genres = self._split_csv(src.get('genres'))
        if genres:
            vmd['genre'] = genres
        directors = self._split_csv(src.get('directors'))
        if directors:
            vmd['director'] = directors
        studios = self._split_csv(src.get('studios'))
        if studios:
            vmd['studio'] = studios
        reg = (src.get('regulatoryRating') or '').strip()
        if reg and reg != 'not_checked':
            vmd['mpaa'] = reg
        try:
            if src.get('imdbRating') and float(src['imdbRating']) > 0:
                vmd['rating'] = float(src['imdbRating'])
                if src.get('totalReviewCount'):
                    vmd['votes'] = int(src['totalReviewCount'])
            elif src.get('amazonRatingsCount') and int(src['amazonRatingsCount']) > 0:
                vmd['votes'] = int(src['amazonRatingsCount'])
                if src.get('amazonAverageRating'):
                    vmd['rating'] = float(src['amazonAverageRating']) * 2.0
        except (TypeError, ValueError):
            pass
        if src.get('seasonNumber') is not None:
            try:
                vmd['season'] = int(src['seasonNumber'])
            except (TypeError, ValueError):
                pass
        if src.get('episodeNumber') is not None:
            try:
                vmd['episode'] = int(src['episodeNumber'])
            except (TypeError, ValueError):
                pass
        badges = src.get('badges') or {}
        if 'isAdultContent' in src or 'adult' in badges:
            vmd['isAdult'] = 1 if (src.get('isAdultContent') or badges.get('adult')) else 0
        if 'dolby51' in badges:
            vmd['audiochannels'] = 6 if badges.get('dolby51') else 2
        if 'uhd' in badges:
            vmd['isUHD'] = bool(badges.get('uhd'))
        if src.get('playbackActions'):
            try:
                vq = src['playbackActions'][0].get('userPlaybackMetadata', {}).get('videoQuality', 'SD')
                if vq and vq != 'SD':
                    vmd['isHD'] = True
            except Exception:
                pass
        trailer = bool(src['isTrailerAvailable']) if 'isTrailerAvailable' in src else None
        return artmeta, vmd, trailer

    def _ingest_atf_response(self, atf_res, request_id='', flush=True):
        return self._ingest_atf_and_v25(request_id=request_id, atf_res=atf_res, v25_res=None, flush=flush)

    def _ingest_atf_and_v25(self, request_id='', atf_res=None, v25_res=None, flush=True):
        if not isinstance(atf_res, dict) and not isinstance(v25_res, dict):
            return None, []
        now = int(time.time())
        v25_data = self._extract_v25_metadata(v25_res) if isinstance(v25_res, dict) else None
        has_atf = isinstance(atf_res, dict) and bool(atf_res)
        is_series_payload = (
            (has_atf and any(k in atf_res for k in ('selectedSeason', 'seasons', 'show', 'episodes')))
            or (v25_data is not None and (v25_data['contentType'] in ('season', 'tvshow') or bool(v25_data['seriesTitleId']) or bool(v25_data['seasons'])))
        )

        with self._dbLock:
            if not is_series_payload:
                atf_aliases = [request_id, (atf_res or {}).get('titleId')] + list((atf_res or {}).get('aliases') or [])
                v25_aliases = [v25_data['titleId']] + v25_data['aliases'] if v25_data else []
                all_aliases = atf_aliases + v25_aliases
                canonical = self._resolve_canonical_gti(all_aliases, preferred=(atf_res or {}).get('titleId') or (v25_data or {}).get('titleId') or request_id)
                if not canonical:
                    return None, []
                compact = self._pick_compact_gti(all_aliases, canonical)
                atf_art, atf_vmd, trailer = self._build_atf_item_meta(atf_res) if has_atf else ({}, {}, None)
                merged_art = dict(atf_art)
                merged_vmd = dict(atf_vmd)
                if v25_data:
                    for k, v in v25_data['artmeta'].items():
                        merged_art.setdefault(k, v)
                    for k, v in v25_data['videometa'].items():
                        if k in ('genre', 'cast', 'director', 'studio', 'rating', 'votes', 'mpaa', 'duration') or k not in merged_vmd:
                            merged_vmd[k] = v
                merged_vmd.setdefault('mediatype', 'movie')
                raw_title = (atf_res or {}).get('title') or (v25_data or {}).get('title') or ''
                clean_t = self.cleanTitle(raw_title) if raw_title else ''
                self._merge_videodata_item(
                    canonical,
                    compact_gti=compact,
                    title=clean_t,
                    artmeta=merged_art,
                    videometa=merged_vmd,
                    aliases=all_aliases,
                    trailer=trailer,
                    atf_at=now if has_atf else None,
                    v25_at=now if v25_data else None,
                    enriched_at=now if (has_atf and v25_data) else None,
                    v25_authoritative=bool(v25_data),
                )
                if flush:
                    self._videodata.flush()
                return canonical, []

            # TV Show / Season / Episodes payload
            show_info = (atf_res or {}).get('show') or {}
            sel_season = (atf_res or {}).get('selectedSeason') or {}
            show_tid = show_info.get('titleId') or (v25_data['seriesTitleId'] if v25_data else '')
            show_aliases = ([show_tid] + list(show_info.get('aliases') or [])) if show_tid else []
            show_gti = self._resolve_canonical_gti(show_aliases, preferred=show_tid) if show_tid else ''
            raw_show_title = show_info.get('title') or sel_season.get('title') or (v25_data['title'] if v25_data else '')
            show_title = self.cleanTitle(raw_show_title) if raw_show_title else ''

            seasons_raw = (atf_res or {}).get('seasons') or (v25_data['seasons'] if v25_data else []) or []
            sel_tid = sel_season.get('titleId') or (v25_data['titleId'] if v25_data else '') or request_id
            sel_num = sel_season.get('seasonNumber')

            ep_known_ids = set()
            for ep in (atf_res or {}).get('episodes') or ():
                if isinstance(ep, dict):
                    if ep.get('titleId'):
                        ep_known_ids.add(ep['titleId'])
                    for a in ep.get('aliases') or ():
                        if a:
                            ep_known_ids.add(a)
            req_belongs_to_season = bool(
                request_id
                and request_id not in show_aliases
                and request_id not in ep_known_ids
            )

            # Resolve all season GTIs first so siblings/children stay strictly ordered
            season_entries = []
            all_season_gtis = []
            seen_s_gtis = set()
            for s in seasons_raw:
                if not isinstance(s, dict):
                    continue
                s_tid = s.get('titleId') or ''
                s_aliases = ([s_tid] + list(s.get('aliases') or []))
                is_sel = bool(
                    (sel_tid and (s_tid == sel_tid or sel_tid in s_aliases))
                    or (sel_num is not None and s.get('seasonNumber') == sel_num)
                )
                if is_sel:
                    if req_belongs_to_season:
                        s_aliases.append(request_id)
                    if sel_season.get('aliases'):
                        s_aliases.extend(sel_season['aliases'])
                    if v25_data and v25_data['titleId'] and (v25_data['titleId'] == s_tid or v25_data['titleId'] in s_aliases or s_tid in v25_data['aliases']):
                        s_aliases.extend([v25_data['titleId']] + v25_data['aliases'])
                s_gti = self._resolve_canonical_gti(s_aliases, preferred=s_tid)
                if s_gti and s_gti not in seen_s_gtis:
                    seen_s_gtis.add(s_gti)
                    all_season_gtis.append(s_gti)
                season_entries.append((s, s_tid, s_gti, s_aliases, is_sel))

            if show_gti:
                self._merge_videodata_item(
                    show_gti,
                    compact_gti=self._pick_compact_gti(show_aliases, show_gti),
                    title=show_title,
                    videometa={'mediatype': 'tvshow'},
                    aliases=show_aliases,
                    children=all_season_gtis,
                )

            sel_v25_matches = bool(
                v25_data and (
                    not sel_tid
                    or not v25_data['titleId']
                    or v25_data['titleId'] == sel_tid
                    or sel_tid in v25_data['aliases']
                    or any(a in v25_data['aliases'] for a in (sel_season.get('aliases') or ()))
                )
            )

            sel_season_gti = ''
            sel_season_art = {}
            sel_season_vmd = {}
            atf_season_art, atf_season_vmd, sel_trailer = self._build_atf_item_meta(sel_season) if sel_season else ({}, {}, None)

            for s, s_tid, s_gti, s_aliases, is_sel in season_entries:
                if not s_gti:
                    continue
                s_num = s.get('seasonNumber')
                s_title = (s.get('displayText') or '').strip()
                if not s_title and s_num is not None:
                    s_title = f"{getString(30167)} {s_num}"
                if not s_title:
                    s_title = self.cleanTitle(s.get('title', ''))
                s_vmd = {'mediatype': 'season'}
                if s_num is not None:
                    s_vmd['season'] = s_num
                if show_title:
                    s_vmd['tvshowtitle'] = show_title
                s_art = {}
                s_trailer = None
                s_atf_at = None
                s_v25_at = None
                s_enriched_at = None
                use_v25 = False
                if is_sel:
                    sel_season_gti = s_gti
                    s_art.update(atf_season_art)
                    s_vmd.update(atf_season_vmd)
                    s_vmd['mediatype'] = 'season'
                    if show_title:
                        s_vmd['tvshowtitle'] = show_title
                    s_trailer = sel_trailer
                    if has_atf and sel_season:
                        s_atf_at = now
                    if sel_v25_matches and v25_data:
                        use_v25 = True
                        s_v25_at = now
                        for k, v in v25_data['artmeta'].items():
                            s_art.setdefault(k, v)
                        for k, v in v25_data['videometa'].items():
                            if k == 'mediatype':
                                continue
                            if k in ('genre', 'cast', 'director', 'studio', 'rating', 'votes', 'mpaa', 'duration') or k not in s_vmd:
                                s_vmd[k] = v
                    if s_atf_at and s_v25_at:
                        s_enriched_at = now
                    sel_season_art = dict(s_art)
                    sel_season_vmd = dict(s_vmd)

                self._merge_videodata_item(
                    s_gti,
                    compact_gti=self._pick_compact_gti(s_aliases, s_gti),
                    title=s_title,
                    artmeta=s_art,
                    videometa=s_vmd,
                    aliases=s_aliases,
                    parent=show_gti or None,
                    siblings=[x for x in all_season_gtis if x != s_gti],
                    trailer=s_trailer,
                    atf_at=s_atf_at,
                    v25_at=s_v25_at,
                    enriched_at=s_enriched_at,
                    v25_authoritative=use_v25,
                )

            # Fallback if seasons_raw was empty (single-season edge case)
            if not sel_season_gti and (sel_season or v25_data):
                s_aliases = ([sel_tid] + list(sel_season.get('aliases') or [])) if sel_tid else []
                if req_belongs_to_season:
                    s_aliases.append(request_id)
                if sel_v25_matches and v25_data:
                    s_aliases.extend([v25_data['titleId']] + v25_data['aliases'])
                sel_season_gti = self._resolve_canonical_gti(s_aliases, preferred=sel_tid or (request_id if req_belongs_to_season else ''))
                if sel_season_gti:
                    s_art = dict(atf_season_art)
                    s_vmd = dict(atf_season_vmd)
                    s_vmd['mediatype'] = 'season'
                    if show_title:
                        s_vmd['tvshowtitle'] = show_title
                    if sel_v25_matches and v25_data:
                        for k, v in v25_data['artmeta'].items():
                            s_art.setdefault(k, v)
                        for k, v in v25_data['videometa'].items():
                            if k != 'mediatype' and (k in ('genre', 'cast', 'director', 'studio', 'rating', 'votes', 'mpaa', 'duration') or k not in s_vmd):
                                s_vmd[k] = v
                    sel_season_art = dict(s_art)
                    sel_season_vmd = dict(s_vmd)
                    self._merge_videodata_item(
                        sel_season_gti,
                        compact_gti=self._pick_compact_gti(s_aliases, sel_season_gti),
                        title=self.cleanTitle(sel_season.get('title', '') or (v25_data or {}).get('title', '')),
                        artmeta=s_art,
                        videometa=s_vmd,
                        aliases=s_aliases,
                        parent=show_gti or None,
                        atf_at=now if has_atf else None,
                        v25_at=now if (sel_v25_matches and v25_data) else None,
                        enriched_at=now if (has_atf and sel_v25_matches and v25_data) else None,
                        v25_authoritative=bool(sel_v25_matches and v25_data),
                    )
                    if show_gti:
                        self._merge_videodata_item(show_gti, children=[sel_season_gti])

            # Update parent TV show with inherited season/v25 metadata (without overwriting existing)
            if show_gti and (sel_season_art or sel_season_vmd):
                show_vmd = {
                    k: v for k, v in sel_season_vmd.items()
                    if k in ('plot', 'year', 'premiered', 'aired', 'genre', 'director', 'cast', 'studio', 'rating', 'votes', 'mpaa', 'isAdult')
                }
                show_vmd['mediatype'] = 'tvshow'
                self._merge_videodata_item(
                    show_gti,
                    artmeta=sel_season_art,
                    videometa=show_vmd,
                    atf_at=now if has_atf else None,
                    v25_at=now if (sel_v25_matches and v25_data) else None,
                    enriched_at=now if (has_atf and sel_v25_matches and v25_data) else None,
                    v25_authoritative=bool(sel_v25_matches and v25_data),
                )

            # Store all episodes from atf_res['episodes']
            episodes_raw = (atf_res or {}).get('episodes') or []
            season_children = []
            season_v25_ready = False
            if sel_season_gti:
                if sel_v25_matches and v25_data:
                    season_v25_ready = True
                else:
                    sv = self._videodata.get(sel_season_gti)
                    if isinstance(sv, dict) and (sv.get('metadata') or {}).get('v25_at'):
                        season_v25_ready = True
                        sel_season_vmd = dict((sv.get('metadata') or {}).get('videometa') or {})

            inherit_ep_keys = ('cast', 'director', 'genre', 'studio', 'rating', 'votes', 'mpaa')
            for ep in episodes_raw:
                if not isinstance(ep, dict):
                    continue
                ep_tid = ep.get('titleId') or ''
                ep_aliases = ([ep_tid] + list(ep.get('aliases') or []))
                if ep.get('playbackActions'):
                    try:
                        pid = ep['playbackActions'][0].get('playbackId')
                        if pid:
                            ep_aliases.append(pid)
                    except Exception:
                        pass
                ep_gti = self._resolve_canonical_gti(ep_aliases, preferred=ep_tid)
                if not ep_gti:
                    continue
                ep_art, ep_vmd, ep_trailer = self._build_atf_item_meta(ep)
                ep_vmd['mediatype'] = 'episode'
                if show_title:
                    ep_vmd['tvshowtitle'] = show_title
                if 'season' not in ep_vmd and sel_season_vmd.get('season') is not None:
                    ep_vmd['season'] = sel_season_vmd['season']
                for k in inherit_ep_keys:
                    if sel_season_vmd.get(k):
                        if k == 'genre' and season_v25_ready:
                            ep_vmd['genre'] = sel_season_vmd['genre']
                        elif k not in ep_vmd:
                            ep_vmd[k] = sel_season_vmd[k]

                ep_parent_id = sel_season_gti or None
                ep_title = self.cleanTitle(ep.get('title', ''))
                self._merge_videodata_item(
                    ep_gti,
                    compact_gti=self._pick_compact_gti(ep_aliases, ep_gti),
                    title=ep_title,
                    artmeta=ep_art,
                    videometa=ep_vmd,
                    aliases=ep_aliases,
                    parent=ep_parent_id,
                    trailer=ep_trailer,
                    atf_at=now,
                    v25_at=now if season_v25_ready else None,
                    enriched_at=now if season_v25_ready else None,
                    v25_authoritative=season_v25_ready,
                )
                if (ep_vmd.get('episode') or 0) > 0 and ep_gti not in season_children:
                    season_children.append(ep_gti)

            if sel_season_gti and has_atf:
                self._merge_videodata_item(sel_season_gti, children=season_children)
            elif sel_season_gti and season_v25_ready and sel_season_vmd:
                sv = self._videodata.get(sel_season_gti)
                ep_kids = list(sv.get('children') or ()) if isinstance(sv, dict) else []
                if ep_kids:
                    self._videodata.preload(ep_kids)
                    ep_patch = {
                        k: sel_season_vmd[k]
                        for k in inherit_ep_keys
                        if sel_season_vmd.get(k) not in (None, '', [], {})
                    }
                    for ep_gti in ep_kids:
                        if ep_gti in self._videodata:
                            self._merge_videodata_item(
                                ep_gti,
                                videometa=ep_patch,
                                v25_at=now,
                                v25_authoritative=True,
                            )

            if flush:
                self._videodata.flush()
            return sel_season_gti or show_gti, season_entries

    def _apply_videodata_to_infolabels(self, infoLabels, contentType, noart=False, item_title=''):
        asins = infoLabels.get('asins', '')
        _, vd = self._resolve_videodata_entry(asins)
        if not isinstance(vd, dict):
            if noart is False and self._s.preload_seasons and contentType in _META_TYPES:
                self._queue_meta_item(asins, item_title or infoLabels.get('title', ''), infoLabels.get('year'), contentType)
            return infoLabels

        meta = vd.get('metadata') or {}
        vmd = meta.get('videometa') or {}
        art = meta.get('artmeta') or {}
        parent_id = vd.get('parent')
        parent_vd = self._videodata.get(parent_id) if parent_id else None
        parent_vmd = ((parent_vd.get('metadata') or {}).get('videometa') or {}) if isinstance(parent_vd, dict) else {}
        parent_art = ((parent_vd.get('metadata') or {}).get('artmeta') or {}) if isinstance(parent_vd, dict) else {}

        grandparent_id = parent_vd.get('parent') if isinstance(parent_vd, dict) else None
        grandparent_vd = self._videodata.get(grandparent_id) if grandparent_id else None
        grandparent_vmd = ((grandparent_vd.get('metadata') or {}).get('videometa') or {}) if isinstance(grandparent_vd, dict) else {}

        def _pick_field(key):
            val = vmd.get(key)
            if val not in (None, '', [], {}):
                return val
            if contentType in ('episode', 'season', 'seasonslist'):
                val = parent_vmd.get(key)
                if val not in (None, '', [], {}):
                    return val
                val = grandparent_vmd.get(key)
                if val not in (None, '', [], {}):
                    return val
            return None

        # Prefer clean localized genres from v2.5 when available
        if meta.get('v25_at') and vmd.get('genre'):
            infoLabels['genre'] = list(vmd['genre'])
        elif not infoLabels.get('genre'):
            g_val = _pick_field('genre')
            if g_val:
                infoLabels['genre'] = list(g_val)

        for k in ('director', 'cast', 'studio'):
            if not infoLabels.get(k):
                val = _pick_field(k)
                if val:
                    infoLabels[k] = list(val)

        if not infoLabels.get('plot'):
            val = _pick_field('plot')
            if val:
                infoLabels['plot'] = val
        if not infoLabels.get('year'):
            val = _pick_field('year')
            if val:
                infoLabels['year'] = str(val)
        if not infoLabels.get('premiered'):
            val = _pick_field('premiered')
            if val:
                infoLabels['premiered'] = val
        if not infoLabels.get('aired'):
            val = _pick_field('aired')
            if val:
                infoLabels['aired'] = val
        if not infoLabels.get('duration'):
            val = vmd.get('duration')
            if val:
                infoLabels['duration'] = val
        if not infoLabels.get('rating'):
            val = _pick_field('rating')
            if val:
                infoLabels['rating'] = val
        if not infoLabels.get('votes'):
            val = _pick_field('votes')
            if val:
                infoLabels['votes'] = val
        if not infoLabels.get('mpaa'):
            val = _pick_field('mpaa')
            if val:
                prefix = AgeRestrictions().GetAgeRating()
                sval = str(val)
                if prefix and not sval.startswith(prefix) and sval != getString(30171):
                    infoLabels['mpaa'] = f'{prefix} {sval}'
                else:
                    infoLabels['mpaa'] = sval
        if not infoLabels.get('TrailerAvailable') and vd.get('trailer'):
            infoLabels['TrailerAvailable'] = True
        if contentType == 'episode':
            if not infoLabels.get('episode') and vmd.get('episode') is not None:
                infoLabels['episode'] = vmd['episode']
            if not infoLabels.get('season') and (vmd.get('season') is not None or parent_vmd.get('season') is not None):
                infoLabels['season'] = vmd['season'] if vmd.get('season') is not None else parent_vmd.get('season')
            if not infoLabels.get('tvshowtitle'):
                tvt = _pick_field('tvshowtitle') or (grandparent_vd.get('title') if isinstance(grandparent_vd, dict) else '')
                if tvt:
                    infoLabels['tvshowtitle'] = tvt
        elif contentType in ('season', 'seasonslist', 'tvshow', 'series'):
            if infoLabels.get('season') is None and vmd.get('season') is not None:
                infoLabels['season'] = vmd['season']
            if not infoLabels.get('tvshowtitle'):
                tvt = vmd.get('tvshowtitle') or (parent_vd.get('title') if isinstance(parent_vd, dict) else '')
                if tvt:
                    infoLabels['tvshowtitle'] = tvt
            if not infoLabels.get('seriesasin') and parent_id:
                infoLabels['seriesasin'] = parent_id
            if not infoLabels.get('totalseasons'):
                if isinstance(parent_vd, dict) and parent_vd.get('children'):
                    infoLabels['totalseasons'] = len(parent_vd['children'])
                elif vd.get('siblings'):
                    infoLabels['totalseasons'] = 1 + len(vd['siblings'])
                elif vd.get('children') and vmd.get('mediatype') == 'tvshow':
                    infoLabels['totalseasons'] = len(vd['children'])

        for art_key in ('thumb', 'poster', 'fanart'):
            if not infoLabels.get(art_key):
                url = art.get(art_key) or (parent_art.get(art_key) if contentType == 'episode' else '')
                if url:
                    infoLabels[art_key] = url

        if noart is False and self._s.preload_seasons and contentType in _META_TYPES:
            retry_after = meta.get('retry_after') or 0
            if retry_after <= time.time() and not self._is_videodata_enriched(vd, contentType, require_v25=True):
                q_id = parent_id if (contentType == 'episode' and parent_id) else asins
                q_ct = 'season' if (contentType == 'episode' and parent_id) else contentType
                q_title = infoLabels.get('tvshowtitle') or item_title or infoLabels.get('title', '')
                self._queue_meta_item(q_id, q_title, infoLabels.get('year'), q_ct)
        return infoLabels

    def enrichMetadata(self, asins, content_type='', title='', year=None, atf_item=None):
        if not asins or not self._s.preload_seasons or self._g.monitor.abortRequested():
            return False
        with self._meta_batch_lock:
            if time.monotonic() < self._meta_retry_backoff.get(asins, 0):
                return False

        self._videodata.sync_if_changed()
        canonical_gti, vd = self._resolve_videodata_entry(asins)
        if canonical_gti:
            self._videodata.preload([canonical_gti])
            if isinstance(vd, dict) and vd.get('parent'):
                self._videodata.preload([vd['parent']])

        vd = self._videodata.get(canonical_gti) if canonical_gti else None
        meta = vd.get('metadata') if isinstance(vd, dict) else {}
        now = time.time()
        is_fresh_full = self._is_videodata_enriched(vd, content_type, require_v25=True)
        if not is_fresh_full and atf_item is None and (isinstance(meta, dict) and (meta.get('retry_after') or 0) > now):
            return False

        has_fresh_atf = bool(atf_item) or (
            isinstance(meta, dict)
            and bool(meta.get('atf_at'))
            and (now - meta.get('atf_at', 0)) < _META_ATF_FRESH
            and (content_type not in ('season', 'seasonslist') or 'children' in vd)
        )

        did_update = False
        if not is_fresh_full:
            if atf_item is None and not has_fresh_atf:
                atf_item = self.getPage('details', 'itemId=' + asins, -2, silent=True)
                if self._g.monitor.abortRequested():
                    return False
            target_v25_id = asins
            if isinstance(atf_item, dict) and isinstance(atf_item.get('selectedSeason'), dict) and atf_item['selectedSeason'].get('titleId'):
                target_v25_id = atf_item['selectedSeason']['titleId']
            elif isinstance(atf_item, dict) and atf_item.get('titleId'):
                target_v25_id = atf_item['titleId']

            v25_item = None
            has_fresh_v25 = bool(isinstance(meta, dict) and meta.get('v25_at') and (now - meta.get('v25_at', 0)) < _META_TTL)
            if not has_fresh_v25:
                v25_item = self.getPage('detail', 'itemId=' + target_v25_id, -2, silent=True)
                if self._g.monitor.abortRequested():
                    return False

            if atf_item is None and v25_item is None and not has_fresh_atf:
                with self._meta_batch_lock:
                    self._meta_retry_backoff[asins] = time.monotonic() + _META_BACKOFF
                if canonical_gti:
                    with self._dbLock:
                        self._videodata.merge_entry(canonical_gti, {'metadata': {'retry_after': int(time.time()) + _META_BACKOFF}}, overwrite=True)
                        self._videodata.flush()
                return False

            canonical_gti, season_entries = self._ingest_atf_and_v25(
                request_id=asins,
                atf_res=atf_item,
                v25_res=v25_item,
                flush=True,
            )
            did_update = bool(canonical_gti)
            v25_ready = has_fresh_v25 or (self._extract_v25_metadata(v25_item) is not None)
            atf_ready = has_fresh_atf or isinstance(atf_item, dict)
            if canonical_gti and (not v25_ready or not atf_ready):
                with self._meta_batch_lock:
                    self._meta_retry_backoff[asins] = time.monotonic() + _META_BACKOFF
                with self._dbLock:
                    self._videodata.merge_entry(canonical_gti, {'metadata': {'retry_after': int(time.time()) + _META_BACKOFF}}, overwrite=True)
                    self._videodata.flush()
        else:
            season_entries = []
            if isinstance(atf_item, dict) and atf_item.get('seasons'):
                for s in atf_item['seasons']:
                    if isinstance(s, dict) and s.get('titleId'):
                        s_gti = self._resolve_canonical_gti([s['titleId']] + list(s.get('aliases') or ()), preferred=s['titleId'])
                        season_entries.append((s, s['titleId'], s_gti, s.get('aliases') or (), s['titleId'] == asins))
            elif isinstance(vd, dict) and vd.get('siblings'):
                for sib_gti in vd['siblings']:
                    season_entries.append(({}, sib_gti, sib_gti, (), False))
            elif isinstance(vd, dict) and vd.get('children') and ((vd.get('metadata') or {}).get('videometa') or {}).get('mediatype') == 'tvshow':
                for ch_gti in vd['children']:
                    season_entries.append(({}, ch_gti, ch_gti, (), False))

        # Automatically enqueue un-enriched sibling seasons & their episodes in background only when preload_all_seasons is enabled
        if season_entries and self._s.preload_all_seasons and not self._g.monitor.abortRequested():
            cand_sids = [s_gti for _, _, s_gti, _, _ in season_entries if s_gti]
            if cand_sids:
                self._videodata.preload(cand_sids)
            missing_seasons = []
            show_name = title
            if canonical_gti and isinstance(self._videodata.get(canonical_gti), dict):
                show_name = ((self._videodata[canonical_gti].get('metadata') or {}).get('videometa') or {}).get('tvshowtitle') or show_name
            cur_ts = time.time()
            for s, s_tid, s_gti, _, is_sel in season_entries:
                if is_sel or not s_tid:
                    continue
                s_vd = self._videodata.get(s_gti) if s_gti else None
                s_retry = ((s_vd.get('metadata') or {}).get('retry_after') or 0) if isinstance(s_vd, dict) else 0
                if s_retry <= cur_ts and not self._is_videodata_enriched(s_vd, 'season', require_v25=True):
                    missing_seasons.append((s_tid, show_name or s.get('title', '')))
            if missing_seasons:
                with self._dbLock:
                    existing_miss = {
                        row[0]
                        for row in self._db.execute(
                            'SELECT asins FROM miss WHERE market_id = ?',
                            (self._g.MarketID,)
                        ).fetchall()
                    }
                    rows = [
                        (self._g.MarketID, s_tid, s_name, '', 'meta:season', '{}')
                        for s_tid, s_name in missing_seasons
                        if s_tid not in existing_miss
                    ]
                    if rows:
                        with self._db:
                            self._db.executemany(
                                'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                                rows
                            )
        return did_update

    @staticmethod
    def cleanTitle(title, search=False):
        if title.isupper():
            title = title.title().replace('[Ov]', '[OV]').replace('Bc', 'BC')
        title = title.replace('\u2013', '-').replace('\u00A0', ' ').replace('[dt./OV]', '').replace('_DUPLICATE_', '')
        if search:
            title = title.lower().replace('?', '').replace('omu', '').split('(')[0].split('[')[0]
        return title.strip()

    def _get_series_lock(self, seriesasin):
        key = (self._g.MarketID, seriesasin)
        with self._series_locks_guard:
            lock = self._series_locks.get(key)
            if lock is None:
                if len(self._series_locks) >= 256:
                    self._series_locks.clear()
                lock = Lock()
                self._series_locks[key] = lock
            return lock

    def _has_missing_items(self):
        with self._dbLock:
            if self._s.preload_seasons:
                row = self._db.execute(
                    'SELECT 1 FROM miss WHERE market_id = ? LIMIT 1',
                    (self._g.MarketID,)
                ).fetchone()
            else:
                row = self._db.execute(
                    "SELECT 1 FROM miss WHERE market_id = ? AND content NOT LIKE 'meta:%' LIMIT 1",
                    (self._g.MarketID,)
                ).fetchone()
        return row is not None

    def _wake_art_service(self, proxy_addr):
        url = f'http://{proxy_addr}/artwake?{urlencode({"mid": self._g.MarketID})}'
        opener = build_opener(ProxyHandler({}))
        req = Request(url, method='GET')
        with opener.open(req, timeout=0.5) as resp:
            return 200 <= resp.status < 300

    def getArtandInfo(self, infoLabels, contentType, item):
        infoLabels = self.getMedia(item, infoLabels)
        want_movie_art = 'movie' in contentType and self._s.tmdb_art > 0
        want_season_art = contentType in ('season', 'seasonslist') and self._s.tvdb_art > 0
        if not want_movie_art and not want_season_art:
            return infoLabels
        asins = infoLabels['asins']
        season = int(infoLabels.get('season', -2))
        series = contentType == 'season' and self._s.disptvshow
        series_art = season > -1 and self._s.useshowfanart and self._s.tvdb_art != 0
        extra = f' and season = {season}' if season > -2 else ''
        miss_queued = False
        with self._dbLock:
            for asin in asins.split(','):
                j = None
                result = self._db.execute(
                    'SELECT info FROM art WHERE market_id = ? AND asin LIKE (?)' + extra,
                    (self._g.MarketID, '%' + asin + '%')
                ).fetchone()
                if result:
                    j = {k: v for k, v in json.loads(result[0]).items() if v != self._g.na and v is not None}
                    if 'poster' in j and contentType != 'episode':
                        infoLabels['thumb'] = j['poster']
                    if 'poster' in j and contentType != 'movie':
                        infoLabels['poster'] = j['poster']
                    if 'fanart' in j:
                        infoLabels['fanart'] = j['fanart']
                    if 'banner' in j:
                        infoLabels['banner'] = j['banner']
                    skip_keys = {'poster', 'fanart', 'banner', 'settings', 'title', 'isPrime'}
                    if 'poster' in j and contentType != 'episode':
                        skip_keys.add('thumb')
                    infoLabels.update({k: v for k, v in j.items() if k not in skip_keys})
                if (series_art and result) or series and 'seriesasin' in infoLabels:
                    result = self._db.execute(
                        'SELECT info FROM art WHERE market_id = ? AND asin LIKE (?) AND season = -1',
                        (self._g.MarketID, '%' + infoLabels['seriesasin'] + '%')
                    ).fetchone()
                    if result:
                        j = {k: v for k, v in json.loads(result[0]).items() if v != self._g.na and v is not None}
                        if 'fanart' in j and series_art:
                            infoLabels['fanart'] = j['fanart']
                        if series:
                            skip_series = {'settings', 'title', 'isPrime'}
                            if 'poster' in j:
                                infoLabels['thumb'] = j['poster']
                                skip_series.add('thumb')
                            infoLabels.update({k: v for k, v in j.items() if k not in skip_series})
                if j is not None:
                    return infoLabels

            if contentType in ['movie', 'seasonslist', 'season']:
                il = {}
                title = infoLabels['title']
                if 'seasonslist' in contentType:
                    title = infoLabels['tvshowtitle']
                    sel_s = item.get('selectedSeason') or {}
                    il = infoLabels if infoLabels['season'] == sel_s.get('seasonNumber') else {}
                elif 'movie' in contentType:
                    il = self.getMedia(item, il)
                with self._db:
                    self._db.execute(
                        'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                        (self._g.MarketID, asins, title, infoLabels['year'], contentType, json.dumps(il))
                    )
                miss_queued = True

        if miss_queued:
            with self._meta_batch_lock:
                if self._meta_queued_asins is not None:
                    self._meta_queued_asins.add(asins)
        return infoLabels

    def _refresh_container(self):
        if self._g.monitor.abortRequested():
            return
        try:
            if xbmc.getCondVisibility('Player.HasMedia'):
                return
            if xbmc.getCondVisibility('Window.IsActive(addonsettings) | Window.IsActive(contextmenu) | Window.IsActive(selectdialog)'):
                return
            folder = xbmc.getInfoLabel('Container.FolderPath') or ''
            plugin = xbmc.getInfoLabel('Container.PluginName') or ''
            if folder.startswith('plugin://plugin.video.amazon') or plugin.startswith('plugin.video.amazon'):
                Log('Refreshing Kodi container after background metadata/artwork update', Log.DEBUG)
                xbmc.executebuiltin('Container.Refresh')
        except Exception as exc:
            Log(f'Container refresh skipped: {exc}', Log.DEBUG)

    def checkMissing(self):
        if not self._has_missing_items():
            return
        proxy_addr = self._s.proxyaddress
        if proxy_addr:
            try:
                if self._wake_art_service(proxy_addr):
                    return
            except Exception as exc:
                Log(f'Art service wake failed, falling back to RunPlugin: {exc}', Log.DEBUG)
        xbmc.executebuiltin(f'RunPlugin({self._g.pluginid}?mode=processMissing)')

    def processMissing(self):
        Log('Starting Fanart Update')
        did_update = False
        while not self._g.monitor.abortRequested():
            with self._dbLock:
                rows = self._db.execute(
                    'SELECT asins, title, year, content, info FROM miss WHERE market_id = ? LIMIT 6',
                    (self._g.MarketID,)
                ).fetchall()
                if not rows:
                    break
                with self._db:
                    self._db.executemany(
                        'DELETE FROM miss WHERE market_id = ? AND asins = ?',
                        [(self._g.MarketID, r[0]) for r in rows]
                    )

            if len(rows) == 1:
                try:
                    if self.retrieveArtWork(*rows[0]):
                        did_update = True
                except Exception as exc:
                    Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
            else:
                with ThreadPoolExecutor(max_workers=min(3, len(rows))) as executor:
                    futures = [executor.submit(self.retrieveArtWork, *row) for row in rows]
                    for fut in as_completed(futures):
                        if self._g.monitor.abortRequested():
                            break
                        try:
                            if fut.result():
                                did_update = True
                        except Exception as exc:
                            Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
        if did_update and not self._g.monitor.abortRequested():
            self._refresh_container()
        Log('Finished Fanart Update')

    def retrieveArtWork(self, asins, title, year, contentType, il):
        if not asins:
            return False
        if contentType and contentType.startswith('meta:'):
            if not self._s.preload_seasons:
                return False
            return bool(self.enrichMetadata(asins, content_type=contentType.split(':', 1)[1], title=title, year=year))

        from .art import Artwork
        item = None
        aw = Artwork()
        il = json.loads(il) if il else {}
        title = self.cleanTitle(title, True)

        if not il:
            item = self.getPage('details', 'itemId=' + asins, -2, silent=True)
            if not item:
                return False
        if item and 'selectedSeason' in item:
            il = self.getInfos(item['selectedSeason'], item, True)
            if len(item.get('seasons') or ()) > 1 and contentType != 'seasonslist' and self._s.preload_all_seasons:
                with self._dbLock:
                    with self._db:
                        for season in item['seasons']:
                            s_id = season['titleId']
                            s_num = season['seasonNumber']
                            if s_num != il['season']:
                                result = self._db.execute(
                                    'SELECT asin FROM art WHERE market_id = ? AND asin LIKE (?)',
                                    (self._g.MarketID, '%' + s_id + '%')
                                ).fetchone()
                                if result is None:
                                    self._db.execute(
                                        'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                                        (self._g.MarketID, s_id, il['tvshowtitle'], None, 'season', '{}')
                                    )
        il['setting'] = self._s.tmdb_art if contentType == 'movie' else self._s.tvdb_art
        season_number = il.get('season', -1)
        seriesasin = il.get('seriesasin')
        artwork = {}

        if contentType == 'movie' and ((self._s.tmdb_art == 1 and il.get('fanart') is None) or self._s.tmdb_art > 1):
            il.update(aw.getTMDBImages(title, year=year)[0])

        series_lock = self._get_series_lock(seriesasin) if ('season' in contentType and seriesasin) else nullcontext()
        with series_lock:
            if 'season' in contentType and ((self._s.tvdb_art == 1 and il.get('fanart') is None) or self._s.tvdb_art > 1):
                if seriesasin and season_number > -1:
                    with self._dbLock:
                        result = self._db.execute(
                            'SELECT art FROM seasons WHERE market_id = ? AND seriesasin LIKE (?) AND season = (?)',
                            (self._g.MarketID, '%' + seriesasin + '%', season_number)
                        ).fetchone()
                        if result:
                            artwork = {season_number: json.loads(result[0])}
                            with self._db:
                                self._db.execute(
                                    'DELETE FROM seasons WHERE market_id = ? AND seriesasin LIKE (?) AND season = (?)',
                                    (self._g.MarketID, '%' + seriesasin + '%', season_number)
                                )
                if not artwork:
                    year = None if season_number > 1 else year
                    artwork = aw.getTVDBImages(self.cleanTitle(il.get('tvshowtitle', title), True), year)
                il.update(artwork.get(season_number, {}))

            with self._dbLock:
                with self._db:
                    if 'season' in contentType and seriesasin:
                        existing_series = self._db.execute(
                            'SELECT asin FROM art WHERE market_id = ? AND asin LIKE (?)',
                            (self._g.MarketID, '%' + seriesasin + '%')
                        ).fetchall()
                        if len(existing_series) == 0:
                            s_il = deepcopy(il)
                            s_il['title'] = il.get('tvshowtitle', title)
                            s_il.update(artwork.get(-1, {}))
                            self._db.execute(
                                'INSERT OR IGNORE INTO art (market_id, asin, season, info, date) VALUES (?, ?, ?, ?, ?)',
                                (self._g.MarketID, seriesasin, -1, json.dumps(s_il), self.days_since_epoch())
                            )
                            if artwork:
                                for s, data in artwork.items():
                                    if s > 0 and s != season_number:
                                        self._db.execute(
                                            'INSERT OR IGNORE INTO seasons (market_id, seriesasin, season, art) VALUES (?, ?, ?, ?)',
                                            (self._g.MarketID, seriesasin, s, json.dumps(data))
                                        )
                    self._db.execute(
                        'INSERT OR IGNORE INTO art (market_id, asin, season, info, date) VALUES (?, ?, ?, ?, ?)',
                        (self._g.MarketID, asins, season_number, json.dumps(il), self.days_since_epoch())
                    )

        if self._s.preload_seasons:
            self.enrichMetadata(
                asins,
                content_type=contentType,
                title=il.get('tvshowtitle') or il.get('title') or title,
                year=year,
                atf_item=item,
            )
        return True

    @staticmethod
    def getAsins(content, crIL=True):
        infoLabels = {'plot': None, 'mpaa': None, 'cast': [], 'year': None, 'premiered': None, 'rating': None, 'votes': None,
                      'isAdult': 1 if content.get('isAdultContent', False) else 0,
                      'director': None, 'genre': None, 'studio': None, 'thumb': None, 'fanart': None, 'isHD': False, 'isUHD': False,
                      'audiochannels': 2, 'TrailerAvailable': False,
                      'asins': content.get('id', content.get('titleId', content.get('channelId', content.get('stationId', '')))),
                      'isPrime': content.get('showPrimeEmblem', False)}

        if infoLabels['isPrime'] is False and 'cardDecoration' in content:
            vmt = get_key('', content, 'cardDecoration', 'playbackLinkAction', 'videoMaterialType')
            if vmt == '':
                msgp = content.get('messagePresentation', content.get('messagePresentationModel', {}))
                imgid = findKey('imageId', msgp)
                infoLabels['isPrime'] = imgid != 'OFFER_ICON'
            else:
                infoLabels['isPrime'] = vmt == 'Feature'

        if 'badges' in content:
            b = content['badges']
            infoLabels['isAdult'] = 1 if b.get('adult', True) else 0
            infoLabels['isPrime'] = b.get('prime', True)
            infoLabels['audiochannels'] = 6 if b.get('dolby51', False) else 2
            infoLabels['isUHD'] = b.get('uhd', False)
        if 'playbackActions' in content and len(content['playbackActions']) > 0:
            pa = content['playbackActions'][0]
            infoLabels['isHD'] = pa['userPlaybackMetadata'].get('videoQuality', 'SD') != 'SD'
            infoLabels['isPrime'] = pa['userPlaybackMetadata'].get('consumable', False) is True

        del content
        return infoLabels if crIL else infoLabels['asins']

    def getInfos(self, item, items='', noart=False):
        item = self.filterDict(item)
        raw_item = item
        infoLabels = self.getAsins(item)
        if 'channelId' in item or 'stationId' in item:
            return self.getChanInfo(item, infoLabels)
        infoLabels['title'] = self.cleanTitle(item['title'])
        infoLabels['contentType'] = infoLabels['mediatype'] = ct = item['contentType'].lower()
        infoLabels['plot'] = item.get('synopsis', '')
        premiered, year = self._parse_release_date(item.get('publicReleaseDate', item.get('releaseDate', 0)))
        if premiered:
            infoLabels['premiered'] = premiered
            infoLabels['aired'] = premiered
            infoLabels['year'] = str(year)
        if items != '':
            infoLabels['tvshowtitle'] = self.cleanTitle(items['show']['title'])
            infoLabels['seriesasin'] = items['show']['titleId']
            infoLabels['totalseasons'] = len(items['seasons'])
            infoLabels['season'] = item.get('seasonNumber')
            if ct == 'seasonslist':
                infoLabels['title'] = item['displayText']
                item = items
        if noart is False:
            infoLabels = self.getArtandInfo(infoLabels, ct, item)
        else:
            infoLabels = self.getMedia(item, infoLabels)

        src_item = raw_item if ct == 'seasonslist' else item
        if 'isAdultContent' in src_item:
            infoLabels['isAdult'] = 1 if src_item['isAdultContent'] else 0
        if src_item.get('genres'):
            infoLabels['genre'] = self._split_csv(src_item['genres'])
        if src_item.get('directors'):
            infoLabels['director'] = self._split_csv(src_item['directors'])
        if src_item.get('studios'):
            infoLabels['studio'] = self._split_csv(src_item['studios'])
        try:
            if src_item.get('imdbRating') and float(src_item['imdbRating']) > 0:
                infoLabels['rating'] = float(src_item['imdbRating'])
                if src_item.get('totalReviewCount'):
                    infoLabels['votes'] = int(src_item['totalReviewCount'])
            elif src_item.get('amazonRatingsCount') and int(src_item['amazonRatingsCount']) > 0:
                infoLabels['votes'] = int(src_item['amazonRatingsCount'])
                if src_item.get('amazonAverageRating'):
                    infoLabels['rating'] = float(src_item['amazonAverageRating']) * 2
        except (TypeError, ValueError):
            pass
        if src_item.get('runtimeMillis'):
            infoLabels['duration'] = int(src_item['runtimeMillis'] / 1000)
        if src_item.get('runtimeSeconds'):
            infoLabels['duration'] = int(src_item['runtimeSeconds'])
        elif not infoLabels.get('duration') and src_item.get('playbackActions'):
            try:
                rt_sec = src_item['playbackActions'][0].get('userPlaybackMetadata', {}).get('runtimeSeconds')
                if rt_sec:
                    infoLabels['duration'] = int(rt_sec)
            except Exception:
                pass
        if src_item.get('isTrailerAvailable'):
            infoLabels['TrailerAvailable'] = True
        if 'episode' in ct:
            infoLabels['episode'] = src_item.get('episodeNumber', 0)
            infoLabels['season'] = src_item.get('seasonNumber', 0)
        if 'regulatoryRating' in src_item:
            if src_item['regulatoryRating'] == 'not_checked' or not src_item['regulatoryRating']:
                infoLabels['mpaa'] = getString(30171)
            else:
                infoLabels['mpaa'] = f"{AgeRestrictions().GetAgeRating()} {src_item['regulatoryRating']}"

        infoLabels = self._apply_videodata_to_infolabels(infoLabels, ct, noart=noart, item_title=infoLabels['title'])

        if 'seasonslist' in ct:
            infoLabels['contentType'] = infoLabels['mediatype'] = 'season'
            return infoLabels
        if ct == 'season' and infoLabels.get('tvshowtitle') and self._s.disptvshow and noart is False:
            infoLabels['title'] = infoLabels['tvshowtitle']
            if infoLabels.get('totalseasons'):
                season_prefix = getString(30253).format(infoLabels['totalseasons'])
                cur_plot = infoLabels.get('plot') or ''
                if not cur_plot.startswith(season_prefix):
                    infoLabels['plot'] = f"{season_prefix}\n\n{cur_plot}" if cur_plot else season_prefix
        if 'live' in ct:
            liveData = findKey('data', item)
            if liveData:
                s = liveData.get('startTime') / 1000
                e = liveData.get('endTime') / 1000
                cur_lang = datetimeParser[loadUser('lang')]
                formstr = f"[B]{{:{cur_lang['date_fmt']}, {cur_lang['time_fmt']}}}[/B]\n\n{{}}"
                infoLabels['plot'] = formstr.format(datetime.fromtimestamp(s), infoLabels['plot'])
                infoLabels['premiered'] = datetime.fromtimestamp(s).strftime('%Y-%m-%d')
                infoLabels['duration'] = e - s
            infoLabels['contentType'] = infoLabels['mediatype'] = 'event'
        return infoLabels

    def getMedia(self, item, infoLabels=None, cust='fanart,thumb,poster'):
        media = {'fanart': {'': ['detailPageHeroImageUrl'],
                            'titleImageUrls': ['WIDE', 'WIDE_PRIME', 'COVER', '']},
                 'thumb': {'': ['titleImageUrl'],
                           'titleImageUrls': ['LEGACY', 'LEGACY_PRIME', 'BOX_ART', '']},
                 'poster': {'titleImageUrls': ['POSTER']}
                 }
        for il, i in media.items():
            if il in cust:
                for k, v in i.items():
                    dic = item if k == '' else item.get(k, {})
                    for m in v:
                        if m in dic and dic[m] is not None and dic[m].strip() != '':
                            if infoLabels is None:
                                return self.cleanIMGurl(dic[m])
                            infoLabels[il] = self.cleanIMGurl(dic[m])
                            break
        return infoLabels

    def getChanInfo(self, item, infoLabels):
        tpe = 'channel' if 'channelId' in item else 'station'
        infoLabels['contentType'] = 'live'
        infoLabels['DisplayTitle'] = infoLabels['title'] = self.cleanTitle(item[tpe + 'Title'])
        infoLabels['thumb'] = self.cleanIMGurl(item.get(tpe + 'ImageUrl'))
        infoLabels['plot'] = ''
        shedule = item.get('schedule')
        upnext = False
        if shedule:
            from datetime import datetime
            ts = time.time()
            for sh in shedule:
                us = sh.get('startTime') / 1000
                ue = sh.get('endTime') / 1000
                if (us <= ts <= ue) or upnext:
                    tm = self.filterDict(sh['titleModel'])
                    infoLabels['plot'] += f"[B]{datetime.fromtimestamp(us):%H:%M} - {datetime.fromtimestamp(ue):%H:%M}  {tm.get('title', '')}[/B]\n"
                    if not upnext:
                        reldate = tm.get('publicReleaseDate', tm.get('releaseDate', 0))
                        reldate = reldate * -1 if reldate < 0 else reldate
                        infoLabels['premiered'] = datetime.fromtimestamp(reldate / 1000).strftime('%Y-%m-%d') if reldate > 0 else None
                        infoLabels['fanart'] = self.cleanIMGurl(item.get(tpe + 'ImageUrl'))
                        infoLabels['thumb'] = self.getMedia(tm, cust='fanart,thumb')
                        infoLabels['plot'] += f"{tm.get('synopsis', '')}\n\n"
                        if item.get('runtimeMillis'):
                            infoLabels['duration'] = tm['runtimeMillis'] / 1000
                    else:
                        break
                    upnext = True
        return infoLabels

    @staticmethod
    def filterDict(d):
        # remove None value keys from dict
        d_filt = {k: v for k, v in d.items() if v is not None}
        return d_filt

    @staticmethod
    def cleanIMGurl(img):
        # r'\.[^/]+(\.[^/]+$)', '\\1'
        return re.sub(r'\._.*_\.', r'.', img) if img else None

    @staticmethod
    def _loadActiveProfile():
        user = loadUser()
        did = user.get('deviceid', '')
        if not did:
            return None
        try:
            cached = json.loads(getConfig('profile', '{}'))
        except (ValueError, TypeError):
            return None
        entry = cached.get(did) if isinstance(cached, dict) else None
        if not isinstance(entry, dict) or not entry.get('name') or not entry.get('id'):
            return None
        token = user.get('token')
        actor_id = token.get('actor_id') if isinstance(token, dict) else None
        if actor_id:
            return entry if entry['id'] == actor_id else None
        return entry if entry.get('isDefault') else None

    @staticmethod
    def _saveActiveProfile(profile, did=None):
        did = did or loadUser('deviceid')
        if not did:
            return
        try:
            cached = json.loads(getConfig('profile', '{}'))
            if not isinstance(cached, dict):
                cached = {}
        except (ValueError, TypeError):
            cached = {}
        cached[did] = {
            'name': profile[0],
            'id': profile[1],
            'thumb': profile[2],
            'isDefault': bool(profile[3]),
        }
        writeConfig('profile', json.dumps(cached))

    def getProfiles(self):
        resp = self.getPage('profiles')
        if not resp or not resp.get('profiles'):
            return False, False
        user = loadUser()
        token = user.get('token')
        actor_id = token.get('actor_id') if isinstance(token, dict) else None
        profiles = []
        active = None
        default_idx = 0
        for item in resp['profiles']:
            n = item.get('name', 'Default')
            pid = item['profileId']
            avatar = get_key(None, item, 'avatar', 'avatarUrls', 'round')
            is_def = item.get('isDefaultProfile', item.get('isDefault', False))
            profiles.append((n, pid, avatar, is_def))
            idx = len(profiles) - 1
            if is_def:
                default_idx = idx
            if actor_id and pid == actor_id:
                active = idx
            elif not actor_id and item.get('isActive', False):
                active = idx
        if active is None:
            active = default_idx
        self._saveActiveProfile(profiles[active], user.get('deviceid'))
        return active, profiles

    def switchProfile(self):
        user = loadUser()
        token = user.get('token')
        if not isinstance(token, dict) or not token.get('parent_refresh'):
            self._g.dialog.ok(self._g.__plugin__, getString(30313))
            return
        active, profiles = self.getProfiles()
        if active is not False and profiles:
            ret = self._g.dialog.select(getString(30024), [i[0] for i in profiles], preselect=active)
            if ret >= 0 and ret != active:
                newtoken = refreshToken(user, profiles[ret][1])
                if newtoken:
                    updateUser('token', newtoken)
                    self._saveActiveProfile(profiles[ret], user.get('deviceid'))
                    xbmc.executebuiltin('Container.Refresh')
                else:
                    self._g.dialog.notification(self._g.__plugin__, getString(30266), xbmcgui.NOTIFICATION_ERROR)

    def languageselect(self):
        loc, lang = LocaleSelector()
        resp = getURL('{}/lps/setDevicePreferredLanguage/v1?'
                      'deviceTypeID={}'
                      '&firmware=fmw%3A22-app%3A3.0.340.20045'
                      '&priorityLevel=2'
                      '&format=json'
                      '&deviceID={}'
                      '&locale={}&osLocale={}&uxLocale={}'
                      '&version=1'
                      '&preferenceType=IMPLICIT'.format(self._g.ATVUrl, self.def_dtid, self._g.deviceID, loc, loc, loc), headers=self._g.headers_android, postdata='')
        if resp.get('success', False):
            updateUser('lang', loc)
            Log(f'Text language changed to [{loc}] {lang}', Log.DEBUG)

    def Route(self, mode, args):
        if mode == 'Search':
            searchString = args.get('searchstring')
            self.Search(searchString)
        elif mode in ['processMissing', 'switchProfile', 'languageselect']:
            getattr(self._g.pv, mode)()
        elif mode == 'ageSettings':
            AgeRestrictions().Settings()
        elif mode == 'getPage':
            self.getPage(args.get('url'), args.get('opt', ''), int(args.get('page', '1')), export=int(args.get('export', '0')))
        elif mode == 'editWatchList':
            self.editWatchList(args.get('url', ''), int(args.get('opt', '0')))
