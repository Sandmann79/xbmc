#!/usr/bin/env python
# -*- coding: utf-8 -*-
import re
import time
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from copy import deepcopy
from threading import Lock
from urllib.parse import quote_plus, urlencode, parse_qs
from urllib.request import ProxyHandler, Request, build_opener

import xbmcgui, xbmc, xbmcplugin

from .singleton import Singleton
from .common import findKey, MechanizeLogin, get_key
from .db import init_dbs
from .logging import LogJSON, Log
from .ages import AgeRestrictions
from .network import getURL, LocaleSelector
from .login import refreshToken
from .itemlisting import addDir, addVideo, setContentAndView
from .users import loadUsers, loadUser, updateUser
from .configs import getConfig, writeConfig
from .l10n import getString, datetimeParser
from .export import SetupLibrary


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
        self.lang = ''
        self._active_did = ''
        self.defparam = ''
        self.configure_runtime()

    def configure_runtime(self, lang=None):
        new_lang = lang if lang else loadUser('lang')
        new_did = self._g.deviceID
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

            if page == 'details':
                if pagenr == -2:
                    return resp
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

    @staticmethod
    def cleanTitle(title, search=False):
        if title.isupper():
            title = title.title().replace('[Ov]', '[OV]').replace('Bc', 'BC')
        title = title.replace('\u2013', '-').replace('\u00A0', ' ').replace('[dt./OV]', '').replace('_DUPLICATE_', '')
        if search:
            title = title.lower().replace('?', '').replace('omu', '').split('(')[0].split('[')[0]
        return title.strip()

    def _should_proxy_art(self, infoLabels, contentType):
        if not self._s.proxyaddress or contentType not in ('movie', 'seasonslist', 'season'):
            return False
        if contentType == 'movie':
            return bool((self._s.tmdb_art == 1 and not infoLabels.get('fanart')) or self._s.tmdb_art > 1 or not infoLabels.get('thumb'))
        return bool((self._s.tvdb_art == 1 and not infoLabels.get('fanart')) or self._s.tvdb_art > 1 or not infoLabels.get('fanart') or not infoLabels.get('poster'))

    def _build_art_proxy_url(self, proxy_addr, asins, season, contentType, field, series_asin='', fallback=''):
        params = {
            'mid': self._g.MarketID,
            'asin': asins,
            's': str(season),
            'ct': contentType,
            'f': field,
        }
        if series_asin:
            params['sa'] = series_asin
        if fallback:
            params['fb'] = fallback
        return f'http://{proxy_addr}/art?{urlencode(params)}'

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
            row = self._db.execute(
                'SELECT 1 FROM miss WHERE market_id = ? LIMIT 1',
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
        if not self._s.preload_seasons:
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
                    il = infoLabels if infoLabels['season'] == item['selectedSeason']['seasonNumber'] else {}
                elif 'movie' in contentType:
                    il = self.getMedia(item, il)
                with self._db:
                    self._db.execute(
                        'INSERT OR IGNORE INTO miss (market_id, asins, title, year, content, info) VALUES (?, ?, ?, ?, ?, ?)',
                        (self._g.MarketID, asins, title, infoLabels['year'], contentType, json.dumps(il))
                    )
                miss_queued = True

        if miss_queued and self._should_proxy_art(infoLabels, contentType):
            proxy_addr = self._s.proxyaddress
            series_asin = infoLabels.get('seriesasin', '')
            orig_thumb = infoLabels.get('thumb') or ''
            orig_poster = infoLabels.get('poster') or orig_thumb
            orig_fanart = infoLabels.get('fanart') or ''
            infoLabels['thumb'] = self._build_art_proxy_url(proxy_addr, asins, season, contentType, 'thumb', series_asin, orig_thumb)
            infoLabels['poster'] = self._build_art_proxy_url(proxy_addr, asins, season, contentType, 'poster', series_asin, orig_poster)
            infoLabels['fanart'] = self._build_art_proxy_url(proxy_addr, asins, season, contentType, 'fanart', series_asin, orig_fanart)
        return infoLabels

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
                    self.retrieveArtWork(*rows[0])
                except Exception as exc:
                    Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
            else:
                with ThreadPoolExecutor(max_workers=min(3, len(rows))) as executor:
                    futures = [executor.submit(self.retrieveArtWork, *row) for row in rows]
                    for fut in as_completed(futures):
                        if self._g.monitor.abortRequested():
                            break
                        try:
                            fut.result()
                        except Exception as exc:
                            Log(f'retrieveArtWork worker error: {exc}', Log.WARNING)
        Log('Finished Fanart Update')

    def retrieveArtWork(self, asins, title, year, contentType, il):
        from .art import Artwork
        item = None
        aw = Artwork()
        il = json.loads(il)
        title = self.cleanTitle(title, True)

        if not asins:
            return
        if not il:
            item = self.getPage('details', 'itemId=' + asins, -2, silent=True)
            if not item:
                return
        if item and 'selectedSeason' in item:
            il = self.getInfos(item['selectedSeason'], item, True)
            if len(item.get('seasons', 0)) > 1 and contentType != 'seasonslist' and self._s.preload_all_seasons:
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
        from datetime import datetime
        item = self.filterDict(item)
        infoLabels = self.getAsins(item)
        if 'channelId' in item or 'stationId' in item:
            return self.getChanInfo(item, infoLabels)
        infoLabels['title'] = self.cleanTitle(item['title'])
        infoLabels['contentType'] = infoLabels['mediatype'] = ct = item['contentType'].lower()
        infoLabels['plot'] = item.get('synopsis', '')
        reldate = item.get('publicReleaseDate', item.get('releaseDate', 0))
        reldate = reldate * -1 if reldate < 0 else reldate
        if reldate > 0:
            infoLabels['premiered'] = datetime.fromtimestamp(reldate / 1000).strftime('%Y-%m-%d')
            infoLabels['year'] = datetime.fromtimestamp(reldate / 1000).strftime('%Y')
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
        if 'seasonslist' in ct:
            infoLabels['contentType'] = infoLabels['mediatype'] = 'season'
            return infoLabels
        infoLabels['isAdult'] = 1 if item.get('isAdultContent', False) else 0
        infoLabels['votes'] = item.get('amazonRatingsCount', 0)
        infoLabels['genre'] = item.get('genres')
        infoLabels['studio'] = item.get('studios')
        if item.get('runtimeMillis'):
            infoLabels['duration'] = item['runtimeMillis'] / 1000
        if item.get('runtimeSeconds'):
            infoLabels['duration'] = item['runtimeSeconds']
        if 'season' in ct and 'tvshowtitle' in infoLabels and self._s.disptvshow and noart is False:
            infoLabels['title'] = infoLabels['tvshowtitle']
            infoLabels['plot'] = f"{getString(30253).format(infoLabels['totalseasons'])}\n\n{infoLabels['plot']}"
        if 'episode' in ct:
            infoLabels['episode'] = item.get('episodeNumber', 0)
            infoLabels['season'] = item.get('seasonNumber', 0)
        if infoLabels['votes'] > 0:
            infoLabels['rating'] = item.get('amazonAverageRating', 1) * 2
        if 'regulatoryRating' in item:
            if item['regulatoryRating'] == 'not_checked' or not item['regulatoryRating']:
                infoLabels['mpaa'] = getString(30171)
            else:
                infoLabels['mpaa'] = f"{AgeRestrictions().GetAgeRating()} {item['regulatoryRating']}"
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
