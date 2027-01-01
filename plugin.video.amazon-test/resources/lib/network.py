#!/usr/bin/env python
# -*- coding: utf-8 -*-

import json
import mechanicalsoup
import random
import re
import requests
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from timeit import default_timer as timer
from uuid import uuid4
from bs4 import BeautifulSoup
from copy import deepcopy
from urllib.parse import urlencode, quote_plus, urlparse, parse_qs
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import xbmcgui

from .common import Globals, Settings, sleep, MechanizeLogin, get_key, findKey
from .logging import Log, WriteLog, LogJSON
from .l10n import getString
from .configs import getConfig, writeConfig
from .metrics import addNetTime

_session = None
_session_no_retry = None
_session_lock = threading.Lock()
_cookie_lock = threading.Lock()
_grabjson_lock = threading.RLock()
_tls = threading.local()
_g = Globals()
_s = Settings()

_NETWORK_EXCEPTIONS = [
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.SSLError,
    requests.exceptions.HTTPError,
    ValueError,
]
try:
    _NETWORK_EXCEPTIONS.append(requests.packages.urllib3.exceptions.InsecurePlatformWarning)
except AttributeError:
    pass
_NETWORK_EXCEPTIONS = tuple(_NETWORK_EXCEPTIONS)


class _RateLimiter:
    """
    Adaptiver Rate-Limiter für paralleles Webscraping:
    - Begrenzt gleichzeitige Requests über ein BoundedSemaphore.
    - Pausiert alle Worker-Threads bei HTTP 429 / 503 oder Captcha-Erkennung mit Exponential Backoff + Jitter.
    """
    def __init__(self, max_concurrent=4):
        self.semaphore = threading.BoundedSemaphore(max_concurrent)
        self._lock = threading.Lock()
        self._cooldown_until = 0.0
        self._consecutive_429 = 0

    def wait_before_request(self):
        while not _g.monitor.abortRequested():
            with self._lock:
                wait_sec = self._cooldown_until - time.monotonic()
            if wait_sec <= 0:
                break
            if _g.monitor.waitForAbort(min(wait_sec, 0.5)):
                break

    def trigger_cooldown(self, retry_after_header=None, reason='HTTP 429/503'):
        with self._lock:
            self._consecutive_429 = min(self._consecutive_429 + 1, 5)
            delay = None
            if retry_after_header:
                try:
                    delay = max(0.0, min(float(retry_after_header), 30.0))
                except (ValueError, TypeError):
                    delay = None
            if delay is None:
                base = min(1.5 * (2 ** (self._consecutive_429 - 1)), 15.0)
                delay = base + random.uniform(0.15, 0.75)
            target = time.monotonic() + delay
            if target > self._cooldown_until:
                self._cooldown_until = target
                Log(f'RateLimiter cooldown ({reason}): pausing parallel workers for {delay:.2f}s', Log.WARNING)

    def record_success(self):
        with self._lock:
            if self._consecutive_429 > 0 and time.monotonic() >= self._cooldown_until:
                self._consecutive_429 = max(0, self._consecutive_429 - 1)


_rate_limiter = _RateLimiter(max_concurrent=4)


def _Error(data):
    if not isinstance(data, dict):
        return str(data) if data else 'HTTP Error'
    code = str(data.get('errorCode') or '').lower()
    msg = str(data.get('message') or '')
    Log(f"{msg} ({code}) ", Log.ERROR)
    if 'invalidrequest' in code:
        return getString(30204)
    elif 'noavailablestreams' in code:
        return getString(30205)
    elif 'notowned' in code:
        return getString(30206)
    elif 'invalidgeoip' in code or 'dependency' in code:
        return getString(30207)
    elif 'temporarilyunavailable' in code:
        return getString(30208)
    else:
        return f"{msg} ({code}) "


def getUA(blacklist=False):
    Log('Switching UserAgent')
    UAlist = json.loads(getConfig('UAlist', json.dumps([])))
    UAcur = ''

    if blacklist:
        UAcur = getConfig('UserAgent')
        UAlist = [i for i in UAlist if i != UAcur]
        writeConfig('UAlist', json.dumps(UAlist))
        Log(f'UA: {UAcur} blacklisted')

    if not UAlist:
        Log('Loading list of common UserAgents')
        result = getURL('https://microlink.io/user-agents.json')
        sorted_ua = result.get('user', {}) if isinstance(result, dict) else {}
        UAlist = [ua for ua in sorted_ua if 'windows' in ua.lower() and ua != UAcur]
        if not UAlist:
            UAlist = ['Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36']
        writeConfig('UAlist', json.dumps(UAlist))
    writeConfig('UserAgent', UAlist[0])
    Log('Using UserAgent: ' + UAlist[0])
    return


def mobileUA(content):
    soup = BeautifulSoup(content, 'html.parser')
    res = soup.find('html')
    res = res.get('class', '') if res else ''
    return True if 'a-mobile' in res or 'a-tablet' in res else False


def _get_session(retry=True):
    global _session, _session_no_retry

    if retry and _session is not None:
        return _session
    if (not retry) and _session_no_retry is not None:
        return _session_no_retry

    with _session_lock:
        if retry:
            if _session is not None:
                return _session
            session = requests.Session()
            retries = Retry(
                total=4,
                backoff_factor=0.6,
                status_forcelist=[500, 502, 503, 504, 408, 429],
                respect_retry_after_header=True,
                raise_on_status=False
            )
            adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=retries)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _session = session
            return session
        else:
            if _session_no_retry is not None:
                return _session_no_retry
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=0)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _session_no_retry = session
            return session


def getURL(url, useCookie=False, silent=False, headers=None, rjson=True, check=False, postdata=None, binary=False, allow_redirects=True):
    getURL.lastResponseCode = 0
    _tls.lastResponseCode = 0
    retval = {} if rjson else ''
    method = 'POST' if postdata is not None else 'HEAD' if check else 'GET'
    headers = {} if not headers else deepcopy(headers)
    session = _get_session(not check)

    if useCookie:
        cj = MechanizeLogin() if isinstance(useCookie, bool) else useCookie
        if not cj or isinstance(cj, bool):
            return retval
        elif isinstance(cj, dict):
            headers.update(cj)
        else:
            with _cookie_lock:
                session.cookies.update(cj)

    def_headers = {'User-Agent': getConfig('UserAgent'),
                   'Accept-Language': _g.userAcceptLanguages,
                   'Accept-Encoding': 'gzip, deflate, br',
                   'Upgrade-Insecure-Requests': '1',
                   'Connection': 'keep-alive'}

    if 'amazon' in url or 'primevideo' in url:
        for k, v in def_headers.items():
            if k not in headers:
                headers[k] = v

    """
    # This **breaks** redirections. Host header OVERRIDES the host in the URL:
    # if the URL is web.eu, but the Host is web.com, request will fetch web.com
    if 'Host' not in headers:
        headers['Host'] = host
    """

    if '/api/' in url:
        headers['X-Requested-With'] = 'XMLHttpRequest'
        method = 'POST'
        if postdata is None:
            parsed_url = urlparse(url)
            postdata = parse_qs(parsed_url.query)
            url = url.split('?')[0]

    if (not silent) or _s.logging:
        dispurl = re.sub(f'(?i){_g.tvdb}|{_g.tmdb}|&token=\\w+|&customerId=\\w+', '', url).strip()
        if postdata is False:
            dispurl += "".join(f'\n{k}: {",".join(v) if isinstance(v, list) else v}' for k, v in postdata.items()) if isinstance(postdata, dict) else postdata
        Log(f"{'check' if check else method.lower()}URL: {dispurl}")

    try:
        req_headers = dict(session.headers)
        req_headers.update(headers)
        getURL.headers = req_headers
        _tls.headers = req_headers
        starttime = timer()
        _rate_limiter.wait_before_request()
        if _g.monitor.abortRequested():
            return retval
        with _rate_limiter.semaphore:
            r = session.request(method, url, data=postdata, headers=req_headers, verify=_s.ssl_verif, stream=True, allow_redirects=allow_redirects, timeout=(10, 20))
            if check and r.status_code in (400, 403, 404, 405, 501):
                r.close()
                r = session.request('GET', url, data=postdata, headers=req_headers, verify=_s.ssl_verif, stream=True, allow_redirects=allow_redirects, timeout=(10, 20))
        getURL.lastResponseCode = r.status_code  # Set last response code
        _tls.lastResponseCode = r.status_code
        if check:
            r.close()
        if r.status_code in (429, 503):
            _rate_limiter.trigger_cooldown(r.headers.get('Retry-After'), f'HTTP {r.status_code}')
        elif 200 <= r.status_code < 400:
            _rate_limiter.record_success()
        response = 'OK' if 400 > r.status_code >= 200 else ''
        if not check:
            try:
                response = r.content if binary else r.json() if rjson else r.text
                if _s.log_http and not binary:
                    WriteLog(BeautifulSoup(r.text, 'html.parser').prettify(), 'html', True, comment=f'<-- {url} -->')
            finally:
                r.close()
        if useCookie and isinstance(response, str) and 'auth-cookie-warning-message' in response:
            Log('Cookie invalid', Log.ERROR)
            _g.dialog.notification(_g.__plugin__, getString(30266), xbmcgui.NOTIFICATION_ERROR)
            return retval
        if useCookie and not isinstance(useCookie, dict):
            if r.cookies or any(h.cookies for h in r.history):
                from .users import saveUserCookies
                with _cookie_lock:
                    saveUserCookies(session.cookies)
    except _NETWORK_EXCEPTIONS as e:
        eType = e.__class__.__name__
        Log(f'Error reason: {e!s} ({eType})', Log.ERROR)
        if 'InsecurePlatformWarning' in eType:
            Log('Using an outdated SSL module.', Log.ERROR)
            _g.dialog.ok('SSL module outdated', 'The SSL module for Python is outdated.',
                         'You can find a Linux guide on how to update Python and its modules for Kodi here: https://goo.gl/CKtygz',
                         'Additionally, follow this guide to update the required modules: https://goo.gl/ksbbU2')
            exit()
        return retval
    res = response
    duration = timer()
    duration -= starttime
    addNetTime(duration)
    Log(f'Download Time: {duration}', Log.DEBUG)
    return res


def getURLData(mode, asin, retformat='json', devicetypeid=_g.dtid_web, version=2, firmware='1', opt='', extra=False,
               useCookie=False, retURL=False, vMT='Feature', dRes='PlaybackUrls,SubtitleUrls,ForcedNarratives',
               proxyEndpoint=None, silent=False):

    playback_req = 'PlaybackUrls' in dRes or 'Widevine2License' in dRes
    url = _g.ATVUrl + '/cdp/' + mode
    url += '?asin=' + asin
    url += '&deviceTypeID=' + devicetypeid
    url += '&firmware=' + firmware
    url += '&deviceID=' + _g.deviceID
    url += '&marketplaceID=' + _g.MarketID
    url += '&format=' + retformat
    url += '&version=' + str(version)
    url += '&gascEnabled=' + str(_g.UsePrimeVideo).lower()
    url += "&subtitleFormat=TTMLv2" if 'SubtitleUrls' in dRes else ''
    url += '&operatingSystemName=Windows' if playback_req and (_g.platform & _g.OS_ANDROID or _g.platform & _g.OS_WEBOS) and devicetypeid == _g.dtid_web and _s.wvl1_device else ''  # cookie auth on android
    if extra:
        url += '&resourceUsage=ImmediateConsumption&consumptionType=Streaming&deviceDrmOverride=CENC' \
               '&deviceStreamingTechnologyOverride=DASH&deviceProtocolOverride=Https' \
               '&deviceBitrateAdaptationsOverride=CVBR%2CCBR&audioTrackId=all'
        url += '&languageFeature=MLFv2'  # Audio Description tracks
        url += '&videoMaterialType=' + vMT
        url += '&desiredResources=' + dRes
        url += '&supportedDRMKeyScheme=DUAL_KEY' if playback_req else ''
        if _s.wvl1_device:
            url += '&deviceVideoCodecOverride=H264' + (',H265' if _s.use_h265 else '')
            url += '&deviceHdrFormatsOverride=' + supported_hdr()
            url += '&deviceVideoQualityOverride=' + ('UHD' if _s.enable_uhd else 'HD')
        elif playback_req and vMT in ('Feature', 'LiveStreaming') and not _s.l3_request_hd:
            # Since Oct 2026 Amazon refuses the HD Widevine license for devices without L1 (software CDM),
            # the license response then holds no license and IS.A retries endlessly. Request SD for both
            # the manifest and the license, so the keys Amazon grants match the streams in the manifest.
            url += '&deviceVideoQualityOverride=SD'

    if retURL:
        return url
    url += opt
    data = getURL(url if not proxyEndpoint else f"http://{getConfig('proxyaddress')}/{proxyEndpoint}/{quote_plus(url)}",
                  useCookie=useCookie, postdata='', silent=silent)
    if isinstance(data, dict) and data:
        errors_by_res = data.get('errorsByResource') or {}
        if 'error' in data:
            return False, _Error(data['error'])
        elif isinstance(errors_by_res, dict) and 'AudioVideoUrls' in errors_by_res:
            return False, _Error(errors_by_res['AudioVideoUrls'])
        elif isinstance(errors_by_res, dict) and 'PlaybackUrls' in errors_by_res:
            return False, _Error(errors_by_res['PlaybackUrls'])
        else:
            return True, data
    return False, 'HTTP Error'


def supported_hdr():
    hdr = []
    if _s.enable_dovi == 'true':
        hdr.append('DolbyVision')
    if _s.enable_hdr10 == 'true':
        hdr.append('Hdr10')
    if len(hdr) == 0:
        hdr.append('None')
    return ','.join(hdr)


_PRS_ENDPOINTS = {
    'VOD': ('/playback/prs/GetVodPlaybackResources', '/playback/drm-vod/GetWidevineLicense'),
    'LIVE': ('/playback/prs/GetLivePlaybackResources', '/playback/drm/GetWidevineLicense'),
    'LINEAR': ('/playback/prs/GetLiveLinearPlaybackResources', '/playback/drm-linear/GetWidevineLicense'),
}

_livetv_env_cache = {}
_livetv_env_lock = threading.Lock()


def _get_ux_locale():
    ux_locale = getConfig('lang') or ''
    if not ux_locale:
        from .users import loadUser
        ux_locale = loadUser('lang') or 'en_US'
    return ux_locale


def _prs_error(err):
    if not isinstance(err, dict):
        return str(err) if err else 'HTTP Error'
    if 'errorCode' in err:
        return _Error(err)
    code = str(err.get('code') or '').strip()
    msg = str(err.get('message') or '').strip()
    code_l = code.lower()
    Log(f'PRS Error: {msg or code} ({code})', Log.ERROR)
    if 'notentitled' in code_l or 'notowned' in code_l:
        return getString(30206)
    if 'geo' in code_l or 'territory' in code_l:
        return getString(30207)
    if 'unavailable' in code_l:
        return getString(30208)
    if 'noavailablestreams' in code_l:
        return getString(30205)
    if 'invalid' in code_l and not msg:
        return getString(30204)
    return f'{msg} ({code})' if (msg and code) else (msg or code or 'HTTP Error')


def _extract_env_from_action(action):
    if not isinstance(action, dict):
        return '', '', ''
    meta = action.get('playbackExperienceMetadata')
    if isinstance(meta, dict) and isinstance(meta.get('playbackEnvelope'), str) and meta['playbackEnvelope']:
        env = meta['playbackEnvelope']
        rtype = str(meta.get('playbackResourceType') or '').upper()
    elif isinstance(action.get('playbackEnvelope'), str) and action['playbackEnvelope']:
        env = action['playbackEnvelope']
        rtype = str(action.get('playbackResourceType') or '').upper()
    else:
        return '', '', ''

    tid = (
        action.get('playbackID')
        or action.get('channelId')
        or action.get('titleId')
        or action.get('titleID')
        or action.get('legacyOfferASIN')
        or ''
    )
    if not rtype:
        vmt = str(action.get('videoMaterialType') or '').lower()
        if vmt == 'live':
            rtype = 'LIVE'
        elif action.get('channelId'):
            rtype = 'LINEAR'
        else:
            rtype = 'VOD'
    return env, tid, rtype


def _extract_all_livetv_envelopes(data):
    """Extract {channel_id: (envelope, expiry_ts)} from /livetv parsed JSON or raw HTML."""
    found = {}
    now = time.time()
    default_exp = now + 1800

    def _record(cid, action):
        if not cid or not isinstance(action, dict):
            return
        env, tid, _ = _extract_env_from_action(action)
        if not env:
            return
        meta = action.get('playbackExperienceMetadata') or action
        exp_ms = meta.get('expiryTime') if isinstance(meta, dict) else None
        exp_ts = min(exp_ms / 1000.0 - 60, now + 3600) if isinstance(exp_ms, (int, float)) and not isinstance(exp_ms, bool) and exp_ms > 0 else default_exp
        found[cid] = (env, max(exp_ts, now + 60))
        if tid and tid != cid:
            found[tid] = (env, max(exp_ts, now + 60))

    def _walk(obj):
        if isinstance(obj, dict):
            st = obj.get('station')
            if isinstance(st, dict) and st.get('id'):
                cid = st['id']
                pa = obj.get('playbackAction') or st.get('playbackAction')
                if isinstance(pa, dict):
                    _record(cid, pa)
                for act in (obj.get('playbackActions') or []):
                    _record(cid, act)
            if obj.get('channelId'):
                _record(obj['channelId'], obj)
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for x in obj:
                _walk(x)

    if isinstance(data, str):
        for sc in re.findall(r'<script[^>]*type="(?:text/template|application/json)"[^>]*>(.*?)</script>', data, re.S):
            if 'playbackEnvelope' not in sc:
                continue
            try:
                _walk(json.loads(sc.strip()))
            except Exception:
                continue
    elif isinstance(data, (dict, list)):
        _walk(data)
    return found


def _extract_playback_envelope(data, target_id='', is_trailer=False, streamtype=0):
    """Extract (playbackEnvelope, resolved_title_id, resource_type) from Amazon Web JSON responses."""
    if not data:
        return None, target_id, None

    if streamtype == 2:
        env_map = _extract_all_livetv_envelopes(data)
        if target_id and target_id in env_map:
            return env_map[target_id][0], target_id, 'LINEAR'
        if not target_id and env_map:
            first_id = next(iter(env_map))
            return env_map[first_id][0], first_id, 'LINEAR'

    strict_gti = isinstance(target_id, str) and target_id.startswith('amzn1.dv.gti.')
    candidates = []

    def _walk(obj, path=''):
        if isinstance(obj, dict):
            # Direct trailer object inside enrichItemMetadata
            if is_trailer and 'trailer' in obj and isinstance(obj['trailer'], dict):
                env, tid, rtype = _extract_env_from_action(obj['trailer'])
                if env:
                    candidates.append((0, env, tid or target_id, 'VOD'))

            # Action / playback dict itself
            env, tid, rtype = _extract_env_from_action(obj)
            if env:
                vmt = str(obj.get('videoMaterialType') or '').lower()
                act_is_trailer = bool(obj.get('isTrailer')) or vmt == 'trailer' or 'trailer' in path.lower()
                if is_trailer:
                    if act_is_trailer:
                        candidates.append((1, env, tid or target_id, 'VOD'))
                elif not act_is_trailer:
                    exact_match = bool(
                        target_id and (tid == target_id or obj.get('legacyOfferASIN') == target_id or obj.get('channelId') == target_id)
                    )
                    if strict_gti and tid and not exact_match:
                        pass
                    else:
                        prio = 10
                        if exact_match:
                            prio = 0
                        elif streamtype in (3, 4) and (vmt == 'live' or rtype == 'LIVE'):
                            prio = 2
                        elif streamtype == 0 and rtype == 'VOD':
                            prio = 3
                        candidates.append((prio, env, tid or target_id, rtype or ('LIVE' if streamtype in (3, 4) else 'VOD')))

            for k, v in obj.items():
                if k == 'schedule':
                    continue
                _walk(v, f'{path}.{k}')
        elif isinstance(obj, list):
            for x in obj:
                _walk(x, path)

    if isinstance(data, dict) and 'enrichments' in data and isinstance(data['enrichments'], dict):
        enr_target = data['enrichments'].get(target_id)
        if isinstance(enr_target, dict):
            _walk(enr_target, f'enrichments.{target_id}')
        if not candidates and not strict_gti:
            _walk(data['enrichments'], 'enrichments')
    else:
        _walk(data)

    if not candidates:
        return None, target_id, None

    candidates.sort(key=lambda item: item[0])
    _, env, tid, rtype = candidates[0]
    if not tid:
        tid = target_id
    return env, tid, rtype


def _extract_event_options(data, target_id=''):
    """Extract (options, heading, notice) for a Sports/Live Event detail page.

    Combines event live-state/entitlement validation with multi-stream discovery:
    - primaryActions (including STREAM_SELECTOR modals) and playbackActions.main.children
    - containers (e.g. Zeitplan, Highlights und Bonusinhalte / Spielzusammenfassungen)
    Returns notice=None when playable streams exist, or notice=<str> when the event is
    upcoming, ended without replay/highlights, or unentitled.
    """
    if not isinstance(data, dict):
        return [], '', None

    state = data.get('state') if isinstance(data.get('state'), dict) else data
    if not isinstance(state, dict):
        return [], '', None

    tid = state.get('pageTitleId') or target_id
    detail = get_key({}, state, 'detail', 'detail', tid) if tid else {}
    if not isinstance(detail, dict):
        detail = {}
    act = get_key({}, state, 'action', 'atf', tid) if tid else {}
    if not isinstance(act, dict):
        act = {}
    msg = act.get('messages') if isinstance(act.get('messages'), dict) else {}
    ent = str(msg.get('entitlementType', 'entitled')).lower() == 'entitled'
    raw_notif = (get_key('', msg, 'buyBoxMessage' if ent else 'focusMessage', 'dvMessage', 'string') or '').replace('{lineBreak}', '\n')
    livestate = str(get_key('', detail, 'liveState', 'id') or '').lower()
    tt = str(detail.get('titleType', '')).lower()
    date_badge = str(detail.get('dateTimeBadge', '') or '')

    options = []
    seen_keys = set()
    existing_tids = set()
    heading = ''

    def _add_action(action, label='', selected=False):
        if not isinstance(action, dict):
            return
        vmt = str(action.get('videoMaterialType') or '').lower()
        if bool(action.get('isTrailer')) or vmt == 'trailer':
            return
        env, opt_tid, rtype = _extract_env_from_action(action)
        opt_tid = opt_tid or action.get('playbackID') or action.get('titleID') or action.get('titleId') or ''
        if not opt_tid:
            return
        is_live = (vmt == 'live') or (not vmt and rtype == 'LIVE')
        opt_st = 3 if is_live else 0
        opt_rtype = 'LIVE' if is_live else 'VOD'
        pres = action.get('presentation') if isinstance(action.get('presentation'), dict) else {}
        lbl = (label or pres.get('primaryLabel') or action.get('label') or '').replace('{lineBreak}', ' / ').strip()
        meta = action.get('playbackExperienceMetadata') if isinstance(action.get('playbackExperienceMetadata'), dict) else {}
        corr_id = meta.get('correlationId') or action.get('correlationId') or ''
        variant = action.get('videoColorVariant') or action.get('variantType') or ''
        dedup_key = (opt_tid, corr_id or variant)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        existing_tids.add(opt_tid)
        options.append({
            'env': env,
            'tid': opt_tid,
            'rtype': opt_rtype,
            'streamtype': opt_st,
            'label': lbl,
            'selected': bool(selected),
        })

    # 1. primaryActions (STREAM_SELECTOR modal or direct PLAY actions)
    for pa in (act.get('primaryActions') or []):
        if not isinstance(pa, dict):
            continue
        pl = pa.get('payload')
        if isinstance(pl, dict) and pl.get('payloadType') == 'MODAL':
            modal = pl.get('modal')
            if isinstance(modal, dict) and modal.get('modalType') == 'STREAM_SELECTOR':
                if not heading:
                    heading = modal.get('header') or ''
                for sec in (modal.get('sections') or []):
                    if not isinstance(sec, dict):
                        continue
                    if not heading:
                        heading = sec.get('header') or ''
                    for sa in (sec.get('actions') or []):
                        if not isinstance(sa, dict) or sa.get('actionType') != 'PLAY':
                            continue
                        apl = sa.get('payload')
                        pb = apl.get('playback') if isinstance(apl, dict) else None
                        if isinstance(pb, dict):
                            pres = sa.get('presentation') if isinstance(sa.get('presentation'), dict) else {}
                            _add_action(pb, label=pres.get('primaryLabel') or pb.get('label') or '', selected=bool(sa.get('isSelected')))
        elif pa.get('actionType') == 'PLAY' and isinstance(pl, dict) and isinstance(pl.get('playback'), dict):
            pres = pa.get('presentation') if isinstance(pa.get('presentation'), dict) else {}
            _add_action(pl['playback'], label=pres.get('primaryLabel') or '', selected=bool(pa.get('isSelected')))

    # 2. playbackActions.main.children (standard Event BuyBox)
    pba = act.get('playbackActions')
    children = pba if isinstance(pba, list) else (get_key([], pba, 'main', 'children') if isinstance(pba, dict) else [])
    for child in (children or []):
        if isinstance(child, dict):
            _add_action(child, selected=bool(child.get('isSelected')))

    # 3. containers (Zeitplan, Highlights und Bonusinhalte / Spielzusammenfassungen)
    containers = get_key([], state, 'containers', tid) if tid else []
    for cont in (containers or []):
        if not isinstance(cont, dict):
            continue
        c_heading = cont.get('title', '')
        for stream in (cont.get('entities') or []):
            if not isinstance(stream, dict):
                continue
            ec = stream.get('entitlementCues') if isinstance(stream.get('entitlementCues'), dict) else {}
            s_state = str(get_key('replay', stream, 'liveInfo', 'status') or 'replay').lower()
            live_badge = 'inactive' not in str(get_key('inactive', ec, 'titleMetadataBadge', 'level') or 'inactive').lower()
            is_entitled = get_key('', ec, 'focusMessage', 'icon') != 'OFFER_ICON'
            widget_type = str(stream.get('widgetType', '')).lower()
            s_tid = stream.get('titleID', '')
            if live_badge and s_state == 'upcoming':
                s_state = 'live'
            if s_state not in ('upcoming', 'ended') and widget_type != 'titlecard' and is_entitled and s_tid and s_tid not in existing_tids:
                existing_tids.add(s_tid)
                is_live = s_state == 'live'
                s_title = stream.get('displayTitle') or stream.get('title') or s_tid
                label = f'{c_heading}: {s_title}' if c_heading else s_title
                options.append({
                    'env': '',
                    'tid': s_tid,
                    'rtype': 'LIVE' if is_live else 'VOD',
                    'streamtype': 3 if is_live else 0,
                    'label': label,
                    'selected': False,
                })

    if options:
        return options, heading, None

    # 4. No explicit action/container streams: check event status and legacy playbackID fallback
    notif = raw_notif
    eff_state = livestate
    if not notif:
        if eff_state == 'ended':
            eff_state = 'replay'
        notif = date_badge
    pid = findKey('playbackID', state)
    if eff_state in ('upcoming', 'ended') or not pid or not ent:
        return [], '', notif

    opt_st = 0 if (eff_state != 'live' and tt == 'event') else 3
    env, env_tid, rtype = _extract_playback_envelope(data, target_id=pid, is_trailer=False, streamtype=opt_st)
    return [{
        'env': env or '',
        'tid': env_tid or pid,
        'rtype': rtype or ('LIVE' if opt_st == 3 else 'VOD'),
        'streamtype': opt_st,
        'label': '',
        'selected': True,
    }], '', None


def _extract_playback_options(data, target_id='', is_trailer=False, streamtype=0):
    """Extract (options, heading) of playable stream versions from Amazon Web JSON responses.

    Each option is a dict: {'env': str, 'tid': str, 'rtype': str, 'streamtype': int, 'label': str, 'selected': bool}.
    Heading is Amazon's localized selector title (e.g. from playbackGroupTreatments or STREAM_SELECTOR modal).
    """
    if not data:
        return [], ''

    if streamtype == 2:
        env_map = _extract_all_livetv_envelopes(data)
        if target_id and target_id in env_map:
            return [{'env': env_map[target_id][0], 'tid': target_id, 'rtype': 'LINEAR', 'streamtype': 2, 'label': '', 'selected': True}], ''
        if not target_id and env_map:
            first_id = next(iter(env_map))
            return [{'env': env_map[first_id][0], 'tid': first_id, 'rtype': 'LINEAR', 'streamtype': 2, 'label': '', 'selected': True}], ''
        return [], ''

    strict_gti = isinstance(target_id, str) and target_id.startswith('amzn1.dv.gti.')
    options = []
    seen = set()
    heading = ''

    def _append_option(action, label='', selected=False, require_distinct_stream=False):
        if not isinstance(action, dict):
            return
        env, tid, rtype = _extract_env_from_action(action)
        if not env:
            return
        vmt = str(action.get('videoMaterialType') or '').lower()
        act_is_trailer = bool(action.get('isTrailer')) or vmt == 'trailer'
        if is_trailer and not act_is_trailer:
            return
        if not is_trailer and act_is_trailer:
            return
        if strict_gti and tid and target_id not in (tid, action.get('legacyOfferASIN'), action.get('channelId')):
            return
        tid = tid or target_id
        pres = action.get('presentation') if isinstance(action.get('presentation'), dict) else {}
        lbl = (label or pres.get('primaryLabel') or action.get('label') or '').replace('{lineBreak}', ' / ').strip()
        meta = action.get('playbackExperienceMetadata') if isinstance(action.get('playbackExperienceMetadata'), dict) else {}
        corr_id = meta.get('correlationId') or action.get('correlationId') or ''
        variant = action.get('videoColorVariant') or action.get('variantType') or ''
        dedup_key = (tid, corr_id or variant) if require_distinct_stream else (tid, corr_id or variant or lbl)
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        opt_rtype = rtype or ('LIVE' if streamtype in (3, 4) else 'VOD')
        opt_st = 1 if is_trailer else (3 if opt_rtype == 'LIVE' else (2 if opt_rtype == 'LINEAR' else 0))
        options.append({
            'env': env,
            'tid': tid,
            'rtype': opt_rtype,
            'streamtype': opt_st,
            'label': lbl,
            'selected': bool(selected),
        })

    # 1. enrichItemMetadata response (primary VOD & sub-stream path)
    if isinstance(data, dict) and isinstance(data.get('enrichments'), dict):
        enr = data['enrichments'].get(target_id)
        if not isinstance(enr, dict) and len(data['enrichments']) == 1 and not strict_gti:
            enr = next(iter(data['enrichments'].values()))
        if isinstance(enr, dict) and not is_trailer:
            pgt = enr.get('playbackGroupTreatments')
            if isinstance(pgt, dict) and isinstance(pgt.get('displayTreatments'), dict):
                heading = pgt['displayTreatments'].get('header') or ''
            for act in (enr.get('playbackActions') or []):
                if isinstance(act, dict):
                    _append_option(act, selected=bool(act.get('isSelected')))
            if options:
                return options, heading

    # 2. Detail page JSON (GrabJSON('/detail/...') fallback, e.g. STREAM_SELECTOR modal)
    if isinstance(data, dict) and not is_trailer and streamtype == 0:
        state = data.get('state') if isinstance(data.get('state'), dict) else data
        action_root = state.get('action') if isinstance(state.get('action'), dict) else {}
        btf_acts = action_root.get('btf') if isinstance(action_root.get('btf'), dict) else {}
        atf_acts = action_root.get('atf') if isinstance(action_root.get('atf'), dict) else {}
        page_tid = state.get('pageTitleId') or ''
        target_act = (
            (btf_acts.get(target_id) if target_id else None)
            or (atf_acts.get(target_id) if target_id else None)
            or (atf_acts.get(page_tid) if page_tid else None)
        )
        if isinstance(target_act, dict):
            for pa in (target_act.get('primaryActions') or []):
                if not isinstance(pa, dict):
                    continue
                pl = pa.get('payload')
                modal = pl.get('modal') if isinstance(pl, dict) and pl.get('payloadType') == 'MODAL' else None
                if isinstance(modal, dict) and modal.get('modalType') == 'STREAM_SELECTOR':
                    if not heading:
                        heading = modal.get('header') or ''
                    for sec in (modal.get('sections') or []):
                        if not isinstance(sec, dict):
                            continue
                        if not heading:
                            heading = sec.get('header') or ''
                        for act in (sec.get('actions') or []):
                            if not isinstance(act, dict) or act.get('actionType') != 'PLAY':
                                continue
                            apl = act.get('payload')
                            pb = apl.get('playback') if isinstance(apl, dict) else None
                            if isinstance(pb, dict):
                                pres = act.get('presentation') if isinstance(act.get('presentation'), dict) else {}
                                lbl = pres.get('primaryLabel') or pb.get('label') or ''
                                _append_option(pb, label=lbl, selected=bool(act.get('isSelected')))
            if not options:
                pba = target_act.get('playbackActions')
                act_list = pba if isinstance(pba, list) else (pba.get('main', {}).get('children', []) if isinstance(pba, dict) else [])
                act_list = [a for a in (act_list or []) if isinstance(a, dict)]
                if target_id:
                    matched = [a for a in act_list if target_id in (a.get('playbackID'), a.get('titleID'), a.get('titleId'), a.get('legacyOfferASIN'))]
                    if matched:
                        act_list = matched
                    elif strict_gti:
                        act_list = []
                for act in act_list:
                    _append_option(act, selected=bool(act.get('isSelected')), require_distinct_stream=True)
            if options:
                return options, heading

    # 3. Generic single-envelope fallback
    env, tid, rtype = _extract_playback_envelope(data, target_id=target_id, is_trailer=is_trailer, streamtype=streamtype)
    if env:
        opt_st = 1 if is_trailer else (3 if rtype == 'LIVE' else (2 if rtype == 'LINEAR' else streamtype))
        return [{'env': env, 'tid': tid, 'rtype': rtype, 'streamtype': opt_st, 'label': '', 'selected': True}], ''
    return [], ''


def getPlaybackOptions(asin, streamtype=0, useCookie=None, detail_data=None, resolve_only=False):
    """Fetch available playback options (with signed playbackEnvelopes), Amazon's selector heading, and optional event notice.

    Returns (options, heading, notice):
      - options: list of {'env', 'tid', 'rtype', 'streamtype', 'label', 'selected'}
      - heading: localized selector title from Amazon (may be '')
      - notice:  None when playable or non-event; str when an Event is upcoming/ended/unentitled
    """
    is_trailer = streamtype == 1
    u_path = '' if _g.UsePrimeVideo else '/gp/video'
    xhr_headers = {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
    cookie_opt = True if useCookie is None else useCookie

    # 1. Live Linear TV channels: check short-TTL cache, then fetch /livetv
    if streamtype == 2:
        now = time.time()
        with _livetv_env_lock:
            cached = _livetv_env_cache.get(asin)
            if cached and cached[1] > now:
                return [{'env': cached[0], 'tid': asin, 'rtype': 'LINEAR', 'streamtype': 2, 'label': '', 'selected': True}], '', None
        raw_html = getURL(f'{_g.BaseUrl}{u_path}/livetv', useCookie=cookie_opt, rjson=False, silent=True)
        if raw_html:
            env_map = _extract_all_livetv_envelopes(raw_html)
            if env_map:
                with _livetv_env_lock:
                    _livetv_env_cache.update(env_map)
                if asin in env_map:
                    return [{'env': env_map[asin][0], 'tid': asin, 'rtype': 'LINEAR', 'streamtype': 2, 'label': '', 'selected': True}], '', None
        return [], '', None

    # 2. Sports / Live Events (top-level): inspect event state, entitlement, main streams & container highlights/schedules
    if streamtype == 3 and not resolve_only:
        ev_data = detail_data or GrabJSON(f'{_g.BaseUrl}{u_path}/detail/{asin}')
        if ev_data:
            options, heading, notice = _extract_event_options(ev_data, target_id=asin)
            if options or notice is not None:
                return options, heading, notice

    if detail_data:
        options, heading = _extract_playback_options(detail_data, target_id=asin, is_trailer=is_trailer, streamtype=streamtype)
        if options:
            return options, heading, None

    # 3. Lightweight enrichItemMetadata API (works for VOD, Trailers, multi-variants, Event Replays/Highlights AND Live sub-streams)
    enr_params = urlencode({
        'metadataToEnrich': json.dumps({'playback': True, 'trailer': True}, separators=(',', ':')),
        'titleIDsToEnrich': json.dumps([asin], separators=(',', ':')),
    })
    enr_data = getURL(f'{_g.BaseUrl}{u_path}/api/enrichItemMetadata?{enr_params}', useCookie=cookie_opt, headers=xhr_headers, silent=True)
    if isinstance(enr_data, dict):
        options, heading = _extract_playback_options(enr_data, target_id=asin, is_trailer=is_trailer, streamtype=streamtype)
        if options:
            return options, heading, None

    # 4. Live Sports / Events fallback: lightweight getLivePage API
    if streamtype in (3, 4):
        lp_params = urlencode({
            'titleID': asin,
            'sections': 'Atf',
            'includeStoWidgets': '0',
            'widgets': json.dumps({'atf': ['BuyBox']}, separators=(',', ':')),
        })
        lp_data = getURL(f'{_g.BaseUrl}{u_path}/api/getLivePage?{lp_params}', useCookie=cookie_opt, headers=xhr_headers, silent=True)
        if isinstance(lp_data, dict):
            options, heading = _extract_playback_options(lp_data, target_id=asin, is_trailer=False, streamtype=streamtype)
            if options:
                return options, heading, None

    # 5. Fallback: full detail page JSON
    det_data = GrabJSON(f'{_g.BaseUrl}{u_path}/detail/{asin}')
    if det_data:
        options, heading = _extract_playback_options(det_data, target_id=asin, is_trailer=is_trailer, streamtype=streamtype)
        if options:
            return options, heading, None

    return [], '', None


def getProgress(asins, useCookie=True):
    """Fetch the progress Amazon keeps for the active profile, made on any device (app, web, Kodi).

    enrichItemMetadata takes many titles at once, so a whole list costs one short request.
    Returns {asin: (position, runtime, watched)}, times in seconds, only for titles that have been started.
    """
    asins = list(dict.fromkeys(a for a in asins if a))
    u_path = '' if _g.UsePrimeVideo else '/gp/video'
    urls = []
    for i in range(0, len(asins), 50):
        enr_params = urlencode({
            'metadataToEnrich': json.dumps({'playback': True}, separators=(',', ':')),
            'titleIDsToEnrich': json.dumps(asins[i:i + 50], separators=(',', ':')),
        })
        urls.append(f'{_g.BaseUrl}{u_path}/api/enrichItemMetadata?{enr_params}')

    progress = {}
    xhr_headers = {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
    try:
        for data in getURLParallel(urls, useCookie=useCookie, headers=xhr_headers).values():
            for asin, item in (data.get('enrichments') or {}).items():
                percentage = get_key(0, item or {}, 'progress', 'percentage')
                if not percentage or get_key(False, item, 'progress', 'isLive'):
                    continue
                position = next((act['resumeTime'] for act in (item.get('playbackActions') or [])
                                 if not act.get('isTrailer') and act.get('resumeTime')), 0)
                watched = percentage >= 90  # same limit as for the local resume points (and Kodi's default)
                if position or watched:
                    progress[asin] = (position, position * 100 / percentage, watched)
    except Exception as exc:  # nice to have, must never keep a list or a video from opening
        Log(f'Progress not available: {exc}', Log.ERROR)
    return progress


def getPlaybackEnvelope(asin, streamtype=0, useCookie=None, detail_data=None):
    """Fetch a signed playbackEnvelope and resolved titleId (GTI) for VOD, Trailer, LiveLinear, or LiveEvent."""
    options, _, _ = getPlaybackOptions(asin, streamtype=streamtype, useCookie=useCookie, detail_data=detail_data, resolve_only=True)
    if not options:
        return None, asin, None
    chosen = next((opt for opt in options if opt.get('selected')), options[0])
    return chosen['env'], chosen['tid'], chosen['rtype']


def _resolve_prs_kind(streamtype, resource_type=None):
    if streamtype == 2:
        return 'LINEAR'
    if streamtype in (3, 4):
        return 'LIVE'
    if streamtype in (0, 1):
        return 'VOD'
    rtype = str(resource_type or '').upper()
    return rtype if rtype in _PRS_ENDPOINTS else 'VOD'


def buildWidevineLicenseUrl(title_id, drm_path, devicetypeid=None):
    dtid = devicetypeid or _g.dtid_web
    ux_locale = _get_ux_locale()
    qs = urlencode({
        'deviceID': _g.deviceID,
        'deviceTypeID': dtid,
        'gascEnabled': str(_g.UsePrimeVideo).lower(),
        'marketplaceID': _g.MarketID,
        'uxLocale': ux_locale,
        'firmware': '1',
        'titleId': title_id,
    })
    return f'{_g.ATVUrl}{drm_path}?{qs}'


def buildPlaybackResourcesRequest(title_id, streamtype, playback_envelope, resource_type=None, request_hd=None,
                                  capability_family='WebPlayer'):
    """Build (prs_path, drm_path, payload_dict) for GetVod/GetLive/GetLiveLinearPlaybackResources."""
    kind = _resolve_prs_kind(streamtype, resource_type)
    prs_path, drm_path = _PRS_ENDPOINTS[kind]

    is_l1 = bool(_s.wvl1_device)
    if request_hd is None:
        request_hd = is_l1 or bool(_s.l3_request_hd)

    if request_hd:
        max_res = '2160p' if (is_l1 and _s.enable_uhd) else '1080p'
        hdcp_level = '2.2' if is_l1 else '1.4'
        codecs = ['H264', 'H265'] if (is_l1 and _s.use_h265) else ['H264']
        hdr_formats = ['None']
        if is_l1:
            for fmt in supported_hdr().split(','):
                if fmt and fmt not in hdr_formats:
                    hdr_formats.append(fmt)
        disp_w, disp_h = (3840, 2160) if max_res == '2160p' else (1920, 1080)
        pb_customizations = {}
    else:
        # Non-L1 (Widevine L3) devices: request SD so Widevine license is not refused with Downgrade.Sd
        max_res = '576p'
        hdcp_level = '1.4'
        codecs = ['H264']
        hdr_formats = ['None']
        disp_w, disp_h = (1920, 1080)
        pb_customizations = {'capVideoDefinition': 'SD'}

    if capability_family == 'LivingRoomPlayer':
        discriminators = {
            'operatingSystem': {'name': 'Android', 'version': '11.0'},
            'hfrControlMode': 'Legacy',
            'displayResolution': {'height': disp_h, 'width': disp_w},
        }
    else:
        discriminators = {
            'operatingSystem': {'name': 'Windows', 'version': '10.0'},
            'hfrControlMode': 'Legacy',
            'displayResolution': {'height': disp_h, 'width': disp_w},
            'middleware': {'name': 'Chrome', 'version': '138.0.0.0'},
            'nativeApplication': {'name': 'Chrome', 'version': '138.0.0.0'},
        }

    global_params = {
        'deviceCapabilityFamily': capability_family,
        'playbackEnvelope': playback_envelope,
        'capabilityDiscriminators': discriminators,
    }

    dash_common = {
        'bitrateAdaptations': ['CBR', 'CVBR'],
        'codecs': codecs,
        'drmKeyScheme': 'DualKey',
        'drmType': 'Widevine',
        'dynamicRangeFormats': hdr_formats,
        'edgeDeliveryAuthorizationSchemes': ['Transparent'],
        'fragmentRepresentations': ['ByteOffsetRange', 'SeparateFile'],
        'frameRates': ['Standard', 'High'],
    }

    pb_settings = {
        'firmware': 'UNKNOWN',
        'playerType': 'xp',
        'responseFormatVersion': '1.0.0',
        'titleId': title_id,
    }

    playable_live_types = {
        'Live': {
            'daiSettings': {'supportsDai': 'notSupported'},
            'embeddedTrickplaySettings': {'supportsEmbeddedTrickplay': 'notSupported'},
        }
    }

    if kind == 'LINEAR':
        global_params['sessionTrackingMode'] = 'WITH_SESSION_HANDOFF'
        global_params['userWatchSessionId'] = str(uuid4())
        payload = {
            'globalParameters': global_params,
            'playbackDataRequest': {},
            'liveLinearPlaybackUrlsRequest': {
                'ads': {
                    'gdpr': {'enabled': False, 'consentMap': {}},
                    'sitePageUrl': f"{_g.BaseUrl}{'' if _g.UsePrimeVideo else '/gp/video'}/livetv",
                },
                'playbackCustomizations': pb_customizations,
                'device': {
                    'firmwareVersion': 'UNKNOWN',
                    'hdcpLevel': hdcp_level,
                    'maxVideoResolution': max_res,
                    'operatingSystem': 'Windows',
                    'playableLiveManifestTypes': playable_live_types,
                    'supportedStreamingTechnologies': ['DASH'],
                    'streamingTechnologies': {'DASH': dash_common},
                },
                'playbackSettingsRequest': pb_settings,
            },
        }
    elif kind == 'LIVE':
        global_params['sessionTrackingMode'] = 'WITH_SESSION_HANDOFF'
        global_params['userWatchSessionId'] = str(uuid4())
        live_req = {
            'ads': {'gdpr': {'enabled': False, 'consentMap': {}}},
            'device': {
                'firmwareVersion': 'UNKNOWN',
                'hdcpLevel': hdcp_level,
                'liveManifestTypes': ['Live'],
                'playableLiveManifestTypes': playable_live_types,
                'maxVideoResolution': max_res,
                'operatingSystem': 'Windows',
                'supportedStreamingTechnologies': ['DASH'],
                'streamingTechnologies': {'DASH': dash_common},
                'thumbnailRepresentations': ['None'],
            },
            'playbackSettingsRequest': pb_settings,
        }
        if not request_hd:
            live_req['capVideoDefinition'] = 'SD'
        payload = {
            'globalParameters': global_params,
            'playbackDataRequest': {},
            'livePlaybackUrlsRequest': live_req,
        }
    else:
        dash_vod = dict(dash_common)
        dash_vod.update({
            'segmentInfoType': 'Base',
            'timedTextRepresentations': ['NotInManifestNorStream', 'SeparateStreamInManifest'],
            'trickplayRepresentations': ['NotInManifestNorStream'],
            'variableAspectRatio': 'supported',
        })
        payload = {
            'globalParameters': global_params,
            'playbackDataRequest': {},
            'timedTextUrlsRequest': {'supportedTimedTextFormats': ['TTMLv2', 'DFXP']},
            'transitionTimecodesRequest': {},
            'vodPlaylistedPlaybackUrlsRequest': {
                'device': {
                    'hdcpLevel': hdcp_level,
                    'maxVideoResolution': max_res,
                    'supportedStreamingTechnologies': ['DASH'],
                    'streamingTechnologies': {'DASH': dash_vod},
                    'displayWidth': disp_w,
                    'displayHeight': disp_h,
                },
                'playbackCustomizations': pb_customizations,
                'playbackSettingsRequest': pb_settings,
            },
        }

    return prs_path, drm_path, payload


def getPlaybackResources(title_id, streamtype, playback_envelope, useCookie=None, devicetypeid=None,
                         proxyEndpoint=None, resource_type=None, request_hd=None, silent=False,
                         capability_family='WebPlayer'):
    """Call Amazon's new PRS endpoints (GetVod/GetLive/GetLiveLinearPlaybackResources)."""
    dtid = devicetypeid or _g.dtid_web
    prs_path, drm_path, payload = buildPlaybackResourcesRequest(
        title_id, streamtype, playback_envelope, resource_type=resource_type, request_hd=request_hd,
        capability_family=capability_family
    )
    ux_locale = _get_ux_locale()
    qs = urlencode({
        'deviceID': _g.deviceID,
        'deviceTypeID': dtid,
        'gascEnabled': str(_g.UsePrimeVideo).lower(),
        'marketplaceID': _g.MarketID,
        'uxLocale': ux_locale,
        'firmware': '1',
        'titleId': title_id,
    })
    req_headers = {
        'Content-Type': 'text/plain',
        'Accept': '*/*',
    }
    if capability_family == 'WebPlayer':
        req_headers['Origin'] = _g.BaseUrl
        req_headers['Referer'] = f'{_g.BaseUrl}/'
    prs_url = f'{_g.ATVUrl}{prs_path}?{qs}'
    drm_url = f'{_g.ATVUrl}{drm_path}?{qs}'
    target_url = prs_url
    cookie_arg = useCookie
    if proxyEndpoint:
        target_url = f"http://{getConfig('proxyaddress')}/{proxyEndpoint}/{quote_plus(prs_url)}"
        # Forward explicit auth headers to localhost proxy so it preserves Web Cookie auth
        cj_proxy = MechanizeLogin() if useCookie is True else useCookie
        if isinstance(cj_proxy, dict):
            req_headers.update(cj_proxy)
        elif cj_proxy and hasattr(cj_proxy, 'items'):
            req_headers['Cookie'] = '; '.join(f'{k}={v}' for k, v in cj_proxy.items())
        cookie_arg = False

    def _post_prs(pl_dict):
        body_str = json.dumps(pl_dict, separators=(',', ':'))
        return getURL(target_url, useCookie=cookie_arg, headers=req_headers, postdata=body_str, silent=silent)

    data = _post_prs(payload)

    # Fallback for titles that require ads/vodPlaybackUrls (e.g., strict AVOD) if playlisted request returns no Main URLs
    if isinstance(data, dict) and 'vodPlaylistedPlaybackUrlsRequest' in payload:
        vp_res = (data.get('vodPlaylistedPlaybackUrls') or {}).get('result') or {}
        pb_pl = vp_res.get('playbackUrls') or {}
        has_main = any(
            isinstance(e, dict) and e.get('type') == 'Main' and e.get('urls')
            for e in (pb_pl.get('intraTitlePlaylist') or [])
        )
        if not has_main and not data.get('globalError') and not data.get('error'):
            Log('vodPlaylistedPlaybackUrls returned no Main stream; falling back to vodPlaybackUrlsRequest', Log.WARNING)
            fb_payload = deepcopy(payload)
            vod_req = fb_payload.pop('vodPlaylistedPlaybackUrlsRequest')
            vod_req['device']['streamingTechnologies']['DASH']['stitchType'] = 'MultiPeriod'
            vod_req['ads'] = {'gdpr': {'enabled': False, 'consentMap': {}}, 'mainContentResumeOffsetHintMillis': 0}
            fb_payload['vodPlaybackUrlsRequest'] = vod_req
            fb_data = _post_prs(fb_payload)
            if isinstance(fb_data, dict) and fb_data:
                data = fb_data

    # Fallback for live/linear titles that require Accumulating or DAI if Live-only returns no urlSets
    for req_key, res_key in (
        ('livePlaybackUrlsRequest', 'livePlaybackUrls'),
        ('liveLinearPlaybackUrlsRequest', 'liveLinearPlaybackUrls'),
    ):
        if isinstance(data, dict) and req_key in payload and not data.get('globalError') and not data.get('error'):
            lr = data.get(res_key) or {}
            if not lr.get('error') and not (lr.get('result') or {}).get('urlSets'):
                Log(f'{res_key} returned no urlSets for Live-only; falling back to Accumulating/DAI', Log.WARNING)
                fb_payload = deepcopy(payload)
                dev = fb_payload[req_key]['device']
                dev['playableLiveManifestTypes'] = {
                    mtype: {
                        'daiSettings': {
                            'supportsDai': 'supported',
                            'supportedDaiFeatures': {'supportsEmbeddedTrickplay': 'supported'},
                        },
                        'embeddedTrickplaySettings': {'supportsEmbeddedTrickplay': 'supported'},
                    }
                    for mtype in ('Accumulating', 'Live')
                }
                if 'liveManifestTypes' in dev:
                    dev['liveManifestTypes'] = ['Accumulating', 'Live']
                fb_data = _post_prs(fb_payload)
                if isinstance(fb_data, dict) and fb_data:
                    data = fb_data

    if not data or not isinstance(data, dict):
        return False, 'HTTP Error', drm_url

    if data.get('globalError'):
        return False, _prs_error(data['globalError']), drm_url
    if 'error' in data:
        return False, _prs_error(data['error']), drm_url

    for res_key in ('vodPlaybackUrls', 'vodPlaylistedPlaybackUrls', 'liveLinearPlaybackUrls', 'livePlaybackUrls'):
        if res_key in data and isinstance(data[res_key], dict) and data[res_key].get('error'):
            return False, _prs_error(data[res_key]['error']), drm_url

    return True, data, drm_url


def getATVData(pg_mode, query='', version=2, useCookie=False, site_id=None):
    # ids: A28RQHJKHM2A2W - ps3 / AFOQV1TK6EU6O - ps4 / A1IJNVP3L4AY8B - samsung / A2E0SNTXJVT7WK - firetv1 /
    #      ADVBD696BHNV5 - montoya / A3VN4E5F7BBC7S - roku / A1MPSLFC7L5AFK - kindle / A2M4YX06LWP8WI - firetv2 /
    # PrimeVideo web device IDs:
    #      A63V4FRV3YUP9 / SILVERLIGHT_PC, A2G17C9GWLWFKO / SILVERLIGHT_MAC, AOAGZA014O5RE / HTML5
    # TypeIDs = {'GetCategoryList': 'firmware=fmw:15-app:1.1.23&deviceTypeID=A1MPSLFC7L5AFK',
    #            'GetSimilarities': 'firmware=fmw:15-app:1.1.23&deviceTypeID=A1MPSLFC7L5AFK',
    #                        'All': 'firmware=fmw:22-app:3.0.211.123001&deviceTypeID=A43PXU4ZN2AL1'}
    #                        'All': 'firmware=fmw:045.01E01164A-app:4.7&deviceTypeID=A3VN4E5F7BBC7S'}
    # TypeIDs = {'All': 'firmware=fmw:17-app:2.0.45.1210&deviceTypeID=A2RJLFEH0UEKI9'}
    _TypeIDs = {True: ['firmware=fmw:28-app:5.2.3&deviceTypeID=A3SSWQ04XYPXBH', 'firmware=fmw:26-app:3.0.265.20347&deviceTypeID=A1S15DUFSI8AUG',
                       'firmware=default&deviceTypeID=A1FYY15VCM5WG1'],
                False: ['firmware=fmw:28-app:5.2.3&deviceTypeID=A1C66CX2XD756O', 'firmware=fmw:26-app:3.0.265.20347&deviceTypeID=A12GXV8XMS007S',
                        'firmware=fmw:045.01E01164A-app:4.7&deviceTypeID=A3VN4E5F7BBC7S']}

    if '?' in query:
        query = query.split('?')[1]
    if query:
        query = '&IncludeAll=T&AID=1&' + query.replace('HideNum=T', 'HideNum=F')
    pg_mode = pg_mode.split('_')[0]
    if '/' not in pg_mode:
        pg_mode = 'catalog/' + pg_mode
    rem_pos = False if re.search('(?i)rolluptoseason=t|contenttype=tvseason', query) else _s.tld_episode_thumbnails

    if 'asinlist=&' not in query.lower():
        titles = 0
        ids = len(_TypeIDs[rem_pos]) - 1
        att = 0
        jsondata = None
        while titles == 0 and att <= ids:
            deviceTypeID = _TypeIDs[rem_pos][att]
            parameter = f'{deviceTypeID}&deviceID={_g.deviceID}&format=json&version={version}&formatVersion=3&marketplaceId={_g.MarketID}'
            if site_id:
                parameter += '&id=' + site_id
            jsondata = getURL(f'{_g.ATVUrl}/cdp/{pg_mode}?{parameter}{query}', useCookie=useCookie)
            if not isinstance(jsondata, dict) or not jsondata:
                return False
            msg = jsondata.get('message') or {}
            body = msg.get('body') or {}
            if msg.get('statusCode') != "SUCCESS":
                Log('Error Code: ' + str(body.get('code', 'UNKNOWN')), Log.ERROR)
                return None
            titles = len(body.get('titles') or [])
            att += 1 if 'StartIndex=0' in query else ids + 1

        result = (jsondata.get('message') or {}).get('body') or {}
        return _sortedResult(result, query) if 'asinlist' in query.lower() else result
    return {}


def _sortedResult(result, query):
    parsed_asins = parse_qs(query.upper(), keep_blank_values=True).get('ASINLIST')
    if not parsed_asins:
        return result
    asinlist = parsed_asins[0].split(',')
    sorteditems = ['empty'] * len(asinlist)

    for item in result.get('titles', []):
        for index, asin in enumerate(asinlist):
            if asin in str(item):
                sorteditems[index] = item
                break
    if sorteditems.count('empty') > 0:
        Log(f"ASINs {[asinlist[n] for n, i in enumerate(sorteditems) if i == 'empty']} not found")

    result['titles'] = sorteditems
    return result


def FQify(URL):
    """ Makes sure to provide correct fully qualified URLs """
    if not URL:
        return ''
    base = _g.BaseUrl
    if '://' in URL:  # FQ
        return URL
    elif URL.startswith('//'):  # Specified domain, same schema
        return base.split(':')[0] + ':' + URL
    elif URL.startswith('/'):  # Relative URL
        return base + URL
    else:  # Hope and pray we never reach this ¯\_(ツ)_/¯
        return base + '/' + URL


def GrabJSON(url, postData=None, cj=None):
    """ Extract JSON objects from HTMLs while keeping the API ones intact """
    from html import unescape

    def Unescape(text):
        if not text.startswith('{&#34;'):
            text = text.replace('&#34;', '\\"')
        text = unescape(text)

        try:
            text = text.encode('latin-1').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass

        return text

    def Merge(o, n, keys=None):
        """ Merge JSON objects with multiple multi-level collisions """
        if keys is None:
            keys = []
        if (not n) or (o == n):  # Nothing to do
            return o
        elif isinstance(n, list) and isinstance(o, list):  # Insert into list
            for item in n:
                if item not in o:
                    o.append(item)
            return o
        elif isinstance(n, set) and isinstance(o, set):  # Insert into set
            for item in n:
                if item not in o:
                    o.add(item)
            return o
        elif isinstance(n, dict) and isinstance(o, dict):
            for k in list(n):  # list() instead of .keys() to avoid py3 iteration errors
                if k not in o:
                    o[k] = n[k]  # Insert into dictionary
                else:
                    o[k] = Merge(o[k], n[k], keys + [k])  # Recurse
            return o
        else:
            # Ignore reporting collisions on metadata we don't care about
            if keys not in [
                ['csrfToken'],
                ['metadata', 'availability', 'description'],
                ['metadata', 'availability', 'severity'],
            ]:
                k = ' > '.join(keys)
                if _s.json_dump_collisions:
                    LogJSON(n, k, optionalName='CollisionNew')
                    LogJSON(o, k, optionalName='CollisionOld')
                Log('Collision detected during JSON objects merging{}, overwriting and praying (type: {})'.format(
                    ' on key “{}”'.format(k) if keys else '',
                    type(n)
                ), Log.WARNING)
            return n

    def Prune(d):
        """ Prune some commonly found sensitive info from JSON response bodies """
        if not d:
            return

        l = d
        if isinstance(l, dict):
            for k in list(l):  # list() instead of .keys() to avoid py3 iteration errors
                if k == 'strings':
                    l[k] = {s: l[k][s] for s in ['AVOD_DP_season_selector'] if s in l[k]}
                if (not l[k]) or (k in ['context', 'params', 'playerConfig', 'refine']):
                    del l[k]
            l = d.values()
        for v in l:
            if isinstance(v, dict) or isinstance(v, list):
                Prune(v)

    def do(url, postData):
        """ Wrapper to facilitate logging """
        headers = {'accept': 'application/json', "X-Requested-With": "XMLHttpRequest"}
        if re.match(r'/(?:gp/video/)?search(?:Default)?/', url):
            up = urlparse(url)
            qs = parse_qs(up.query)
            if 'from' in list(qs):  # list() instead of .keys() to avoid py3 iteration errors
                qs['startIndex'] = qs['from']
                del qs['from']
            up = up._replace(query=urlencode([(k, v) for k, l in qs.items() for v in l]))
            url = up.geturl()
        if '/api/storefront' in url:
            postData = ""
        if '/api/' in url:
            headers = None
        r = getURL(FQify(url), silent=True, useCookie=cj if cj else True, rjson=False, postdata=postData, headers=headers)
        if not r:
            return None
        r = r.strip()
        if '/api/' in url:
            try:
                o = json.loads(Unescape(r))
            except ValueError as exc:
                Log(f'GrabJSON invalid API JSON for {url}: {exc}', Log.ERROR)
                return None
            if _s.json_dump_raw:
                Prune(o)
        else:
            if '<!doctype html>' in r[:256].lower() or r.startswith('<'):
                m = HTMLdoc(r)
            else:
                try:
                    m = json.loads(r)
                except ValueError as exc:
                    Log(f'GrabJSON invalid JSON for {url}: {exc}', Log.ERROR)
                    return None
            if not isinstance(m, dict):
                return None
            if ('widgets' in m) and ('Storefront' in m['widgets']):
                m = m['widgets']['Storefront']
            elif 'body' in m or 'props' in m or 'init' in m:
                bodies = findKey('body', m)
                sw = findKey('siteWide', m)
                m = m.get('props', m.get('init', m))
                if not isinstance(m, dict):
                    m = {}
                if bodies:
                    if isinstance(sw, dict) and sw.get('bodyStart'):
                        for bs in sw['bodyStart']:
                            if isinstance(bs, dict) and bs.get('name') == 'navigation-bar' and 'props' in bs:
                                m = bs['props']
                    else:
                        m = bodies['sitewide'].get('sitewide-navigation-bar', {}) if (isinstance(bodies, dict) and isinstance(bodies.get('sitewide'), dict)) else {}
                        if isinstance(bodies, dict):
                            bodies = [bodies]
                    if isinstance(bodies, list):
                        for body in bodies:
                            if not isinstance(body, dict):
                                continue
                            body = body.get('props', body)
                            if not isinstance(body, dict):
                                continue
                            for p in ['atf', 'btf', 'landingPage', 'browse', 'search', 'categories', 'genre']:
                                Merge(m, body.get(p, {}))
                            for p in ['content', 'containers', 'pagination', 'profiles', 'permissions']:
                                Merge(m, {p: body.get(p, {})})
                if _s.json_dump_raw:
                    # Prune useless/sensitive info
                    for k in list(m):  # list() instead of .keys() to avoid py3 iteration errors
                        if (not m[k]) or (k in ['copyright', 'links', 'logo', 'params', 'playerConfig', 'refine']):
                            del m[k]
                    if 'state' in m:
                        st = m['state']
                        for k in list(st):  # list() instead of .keys() to avoid py3 iteration errors
                            if not st[k]:
                                del st[k]
                            elif k in ['features', 'customerPreferences']:
                                del st[k]
            else:
                m = {}
            # Prune sensitive context info and merge into o
            if _s.json_dump_raw:
                Prune(m)
            o = m
        return o if o else None

    def HTMLdoc(r):
        matches = BeautifulSoup(r, 'html.parser').find_all('script', {'type': re.compile('(?:text/template|application/json)')})
        if not matches:
            matches = Captcha(r)
            if not matches:
                Log('No JSON objects found in the page', Log.ERROR)
                return None

        # Create a single object containing all the data from the multiple JSON objects in the page
        o = {}
        for m in matches:
            tag_id = m.get('id')
            if tag_id and 'hydration-data' not in tag_id:
                continue
            if not m.string:
                continue
            try:
                parsed = json.loads(Unescape(m.string.strip()))
            except ValueError:
                continue
            if isinstance(parsed, dict):
                Merge(o, parsed)
        return o if o else None

    def Captcha(r):
        with _grabjson_lock:
            _rate_limiter.trigger_cooldown(reason='Captcha/MFA challenge detected')
            from .login import MFACheck
            from .common import parseHTML
            u = FQify(url)
            cj_cap = MechanizeLogin()
            if not cj_cap:
                return False
            br = mechanicalsoup.StatefulBrowser(soup_config={'features': 'html.parser'})
            br.session.headers = dict(getattr(_tls, 'headers', None) or getattr(getURL, 'headers', {}))
            br.set_cookiejar(cj_cap)
            br.open_fake_page(r, u)
            r, soup = parseHTML(br)
            if any(sp in r for sp in _g.mfa_keywords):
                br = MFACheck(br, '', soup)
                if br is None:
                    return False
                if br.get_current_form() is not None:
                    br.submit_selected()
                from .users import saveUserCookies
                with _cookie_lock:
                    saveUserCookies(cj_cap)
                r = getURL(u, useCookie=True, rjson=False, postdata=postData)
                if not r:
                    return False
                br.open_fake_page(r, u)
                r, soup = parseHTML(br)
                WriteLog(r, 'captcha-webapi')
            return BeautifulSoup(r, 'html.parser').find_all('script', {'type': re.compile('(?:text/template|application/json)')})

    j = do(url, postData)
    LogJSON(j, url)
    return j


def getURLParallel(urls, useCookie=False, rjson=True, headers=None, max_workers=4):
    """
    Ruft mehrere URLs parallel und rate-limitiert über den globalen Connection-Pool ab.
    Gibt ein Dict {url: response} in deterministischer Reihenfolge zurück.
    """
    unique_urls = list(dict.fromkeys(u for u in urls if u))
    if not unique_urls:
        return {}
    if useCookie:
        useCookie = MechanizeLogin()
        if not useCookie:
            return {}
    if len(unique_urls) == 1:
        u0 = unique_urls[0]
        return {u0: getURL(u0, useCookie=useCookie, silent=True, headers=headers, rjson=rjson)}

    results = {}
    workers = min(max_workers, len(unique_urls), 4)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_url = {
            executor.submit(getURL, u, useCookie=useCookie, silent=True, headers=headers, rjson=rjson): u
            for u in unique_urls
        }
        for future in as_completed(future_to_url):
            u = future_to_url[future]
            if _g.monitor.abortRequested():
                break
            try:
                results[u] = future.result()
            except Exception as exc:
                Log(f'getURLParallel error for {u}: {exc}', Log.ERROR)
                results[u] = {} if rjson else ''
    return {u: results.get(u, {} if rjson else '') for u in unique_urls}


def GrabJSONParallel(urls, max_workers=4):
    """
    Lädt und parst mehrere Web-API-Seiten (HTML oder JSON) parallel in Worker-Threads
    unter Berücksichtigung des adaptiven Rate-Limiters.
    Gibt ein Dict {url: parsed_json_dict} zurück.
    """
    unique_urls = list(dict.fromkeys(u for u in urls if u))
    if not unique_urls:
        return {}
    cj = MechanizeLogin()
    if not cj:
        return {}
    if len(unique_urls) == 1:
        u0 = unique_urls[0]
        return {u0: GrabJSON(u0, cj=cj)}

    results = {}
    workers = min(max_workers, len(unique_urls), 4)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_url = {executor.submit(GrabJSON, u, None, cj): u for u in unique_urls}
        for future in as_completed(future_to_url):
            u = future_to_url[future]
            if _g.monitor.abortRequested():
                break
            try:
                results[u] = future.result()
            except Exception as exc:
                Log(f'GrabJSONParallel error for {u}: {exc}', Log.ERROR)
                results[u] = None
    return {u: results.get(u) for u in unique_urls}


def LocaleSelector():
    from .l10n import datetimeParser
    from .common import get_user_lang
    cj = MechanizeLogin()
    if not cj:
        exit()

    if _g.UsePrimeVideo or _s.data_source == 1:
        from .users import loadUser
        langs = [(k, v['language']) for k, v in datetimeParser.items() if 'language' in v]
        l = get_user_lang(cj)
        presel = [i for i, x in enumerate(langs) if x[0] == l]
        '''
        resp = GrabJSON(_g.BaseUrl + '/api/getLanguageSettingsPage?subPage=language&widgetArgs=%7B%7D')
        for widget in resp['widgets']:
            if widget['widgetType'] == 'languages':
                langs = [(l['locale'], l['text'], l.get('selected') is not None) for l in widget['content']['languages']]
        '''
    else:
        # TLDs doesn't store locale in cookie by default
        from mechanicalsoup import StatefulBrowser
        br = StatefulBrowser(soup_config={'features': 'html.parser'})
        br.set_cookiejar(cj)
        br.session.headers.update({'User-Agent': getConfig('UserAgent')})
        br.open(_g.BaseUrl + '/customer-preferences/edit')
        WriteLog(str(br.get_current_page()), 'langsel')
        langs = [(elem.label.input.get('value'), elem.get_text(strip=True), elem.label.input.get('checked') is not None)
                 for elem in br.get_current_page().find_all('div', attrs={'data-a-input-name': 'lop'})
                 if elem.label and elem.label.input]
        presel = [i for i, x in enumerate(langs) if x[2] is True]

    if len(langs) < 1:
        _g.dialog.notification(_g.__plugin__, getString(30270))
        exit()

    sel = _g.dialog.select(getString(30115), [x[1] for x in langs], preselect=presel[0] if presel else -1)
    if sel < 0:
        _g.addon.openSettings()
        exit()
    else:
        return langs[sel][0], langs[sel][1]
