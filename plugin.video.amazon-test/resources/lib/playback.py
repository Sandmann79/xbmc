#!/usr/bin/env python
# -*- coding: utf-8 -*-

import base64
import os
import re
import shlex
import json
import subprocess
import threading
import time
from copy import deepcopy
from os.path import join as OSPJoin
from urllib.parse import quote_plus, urlencode

import xbmc, xbmcgui, xbmcvfs, xbmcplugin
from inputstreamhelper import Helper

from .common import Globals, Settings, jsonRPC, sleep, MechanizeLogin, get_key
from .db import get_resume_point, save_resume_point
from .logging import Log
from .configs import getConfig
from .network import getURL, getURLData, getATVData, getPlaybackEnvelope, getPlaybackOptions, getPlaybackResources, getProgress
from .l10n import getString


_g = Globals()
_s = Settings()


def _playDummyVid():
    if not hasattr(_playDummyVid, 'played'):
        dummy_video = OSPJoin(_g.PLUGIN_PATH, 'resources', 'art', 'dummy.wav')
        xbmcplugin.setResolvedUrl(_g.pluginhandle, True, xbmcgui.ListItem(path=dummy_video))
        Log('Playing Dummy Audio', Log.DEBUG)
    _playDummyVid.played = True
    return


def _getListItem(li):
    return xbmc.getInfoLabel(f'ListItem.{li}')


def _Input(mousex=0, mousey=0, click=0, keys=None, delay='0.2'):
    import pyautogui
    '''Control the user's mouse and/or keyboard.
       Arguments:
         mousex, mousey - x, y co-ordinates from top left of screen
         keys - list of keys to press or single key
    '''
    screenWidth, screenHeight = pyautogui.size()
    mousex = int(screenWidth / 2) if mousex == -1 else mousex
    mousey = int(screenHeight / 2) if mousey == -1 else mousey
    exit_cmd = [('alt', 'f4'), ('ctrl', 'shift', 'q'), ('command', 'q')][(_g.platform & -_g.platform).bit_length() - 1]

    if keys:
        if '{EX}' in keys:
            pyautogui.hotkey(*exit_cmd)
        else:
            pyautogui.press(keys, interval=delay)
    else:
        pyautogui.moveTo(mousex, mousey)
        if click:
            pyautogui.click(clicks=click)

    Log(f'Input command: Mouse(x={mousex}, y={mousey}, click={click}), Keyboard({keys})')


def PlayVideo(name, asin, adultstr, streamtype, forcefb=0, kodi_resume=False):
    def _check_output(*popenargs, **kwargs):
        p = subprocess.Popen(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, *popenargs, **kwargs)
        out, err = p.communicate()
        retcode = p.poll()
        if retcode != 0:
            c = kwargs.get("args")
            if c is None:
                c = popenargs[0]
                e = subprocess.CalledProcessError(retcode, c)
                e.output = str(out) + str(err)
                Log(e, Log.ERROR)
        return out.decode('utf-8').strip()

    def _extrFr(data):
        fps_string = re.compile('frameRate="([^"]*)').findall(data)[0]
        num, _, den = fps_string.partition('/')
        fr = round(float(num) / float(den or 1), 3)
        return str(fr).replace('.0', '')

    def _ParseStreams(suc, data, retmpd=False, bypassproxy=False, webid=False, streamtype=0):
        HostSet = 'Cloudfront' if _s.pref_host == 'Auto' and (not _s.audio_description) and (streamtype < 2) and webid else _s.pref_host
        bypassproxy = bypassproxy if streamtype != 1 else True
        subUrls = []
        hosts = []
        auxKey = None

        if not suc:
            return False, data, None

        timecodes = data.get('transitionTimecodes', {}) or {}
        if 'skipElements' not in timecodes and isinstance(timecodes.get('result'), dict):
            skip_map = {'SKIP_INTRO': 'INTRO', 'SKIP_RECAP': 'RECAP'}
            skip_elems = []
            for ev in (timecodes['result'].get('events') or []):
                ev_type = ev.get('eventType', '')
                if ev_type in skip_map and ev.get('startTimeMs') is not None and ev.get('endTimeMs') is not None:
                    skip_elems.append({
                        'elementType': skip_map[ev_type],
                        'startTimecodeMs': ev['startTimeMs'],
                        'endTimecodeMs': ev['endTimeMs'],
                    })
            timecodes = {'skipElements': skip_elems}

        if retmpd:
            if 'subtitles' in data:
                subUrls = [sub['url'] for sub in data['subtitles'] if isinstance(sub, dict) and 'url' in sub]
            elif isinstance(data.get('timedTextUrls'), dict) and isinstance(data['timedTextUrls'].get('result'), dict):
                tt_res = data['timedTextUrls']['result']
                for key in ('subtitleUrls', 'forcedNarrativeUrls'):
                    for sub in (tt_res.get(key) or []):
                        if isinstance(sub, dict) and sub.get('url'):
                            subUrls.append(sub['url'])

        def _order_url_sets(url_sets, default_id):
            ordered = list(url_sets)
            if default_id:
                for item in ordered:
                    if isinstance(item, dict) and item.get('urlSetId') == default_id:
                        ordered.insert(0, item)
                        break
            return ordered

        if isinstance(data.get('vodPlaybackUrls'), dict) and isinstance(data['vodPlaybackUrls'].get('result'), dict):
            pb = data['vodPlaybackUrls']['result'].get('playbackUrls', {})
            hosts = _order_url_sets(pb.get('urlSets') or [], pb.get('defaultUrlSetId'))
        elif isinstance(data.get('vodPlaylistedPlaybackUrls'), dict) and isinstance(data['vodPlaylistedPlaybackUrls'].get('result'), dict):
            pb = data['vodPlaylistedPlaybackUrls']['result'].get('playbackUrls', {})
            for entry in (pb.get('intraTitlePlaylist') or []):
                if isinstance(entry, dict) and entry.get('type') == 'Main' and entry.get('urls'):
                    hosts = list(entry['urls'])
                    break
        elif isinstance(data.get('liveLinearPlaybackUrls'), dict) and isinstance(data['liveLinearPlaybackUrls'].get('result'), dict):
            ll = data['liveLinearPlaybackUrls']['result']
            hosts = _order_url_sets(ll.get('urlSets') or [], ll.get('defaultUrlSetId'))
        elif isinstance(data.get('livePlaybackUrls'), dict) and isinstance(data['livePlaybackUrls'].get('result'), dict):
            lp = data['livePlaybackUrls']['result']
            hosts = _order_url_sets(lp.get('urlSets') or [], lp.get('defaultUrlSetId'))
        elif 'audioVideoUrls' in data:
            hosts = data['audioVideoUrls']['avCdnUrlSets']
        elif 'playbackUrls' in data:
            defid = data['playbackUrls']['defaultUrlSetId']
            h_dict = data['playbackUrls']['urlSets']
            hosts = [h_dict[k] for k in h_dict]
            hosts.insert(0, h_dict[defid])
            if 'auxCacheKey' in data['playbackUrls'] and len(data['playbackUrls']['auxCacheKey']) > 0:
                auxKey = data['playbackUrls']['auxCacheKey'][1:]

        Log(f"auxCacheKey: {auxKey}", Log.DEBUG)

        while hosts:
            prefHost = False if (HostSet == 'Auto' or HostSet.lower() not in str(hosts).lower()) else HostSet
            matched_any = False
            for cdn in list(hosts):
                cdn_item = cdn

                if isinstance(cdn, dict) and 'urls' in cdn and isinstance(cdn['urls'], dict) and 'manifest' in cdn['urls']:
                    cdn = cdn['urls']['manifest']
                cdn_name = str(cdn.get('cdn', '')) if isinstance(cdn, dict) else ''
                if prefHost and prefHost.lower() not in cdn_name.lower():
                    continue
                matched_any = True
                Log('Using Host: ' + cdn_name)

                urlset = cdn['avUrlInfoList'][0] if 'avUrlInfoList' in cdn else cdn

                mpd_data = getURL(urlset['url'], rjson=False, check=retmpd)
                if not mpd_data:
                    hosts.remove(cdn_item)
                    Log('Host not reachable: ' + cdn_name)
                    continue

                returl = urlset['url']
                Log(f"returl before mod: {returl}", Log.DEBUG)
                if auxKey and auxKey in returl:
                    regex = r'(.*\/)([^\/]*' + auxKey + r'[^\/]*\/)'
                    returl = re.sub(regex, r'\1', returl)
                if (not _s.audio_description) and (streamtype < 2) and webid:
                    while '$' in returl:
                        regex = r'(.*\/)([^\/]*\$[^\/]*\/)'
                        returl = re.sub(regex, r'\1', returl)
                    if 'amazon.pv-cdn.net' in returl:
                        returl = returl.replace('/dm/', '/')
                    returl = re.sub(r'(\/ww_[^\/]*)', '', returl)
                    returl = returl.replace('/ondemand/', '/').replace('/iad_2/', '/')
                    if not getURL(returl, rjson=False, check=retmpd):
                        returl = urlset['url']

                if not bypassproxy:
                    returl = f'http://{_s.proxyaddress}/mpd/{quote_plus(returl)}'

                return (returl, subUrls, timecodes) if retmpd else (True, _extrFr(mpd_data), None)
            if not matched_any:
                break
        return False, getString(30217), None

    def _getCmdLine(videoUrl, asin):
        scr_path = _s.scr_path
        br_path = _s.br_path.strip()
        scr_param = _s.scr_param.strip()
        kiosk = _s.kiosk == 'true'
        appdata = _s.ownappdata == 'true'
        cust_br = _s.cust_path == 'true'
        nobr_str = getString(30198)
        frdetect = _s.framerate == 'true'

        if _s.playmethod == 1:
            if not xbmcvfs.exists(scr_path):
                return False, nobr_str

            if frdetect:
                cookie = MechanizeLogin(preferToken=False)
                env, resolved_tid, rtype = getPlaybackEnvelope(asin, streamtype=0, useCookie=cookie)
                if env:
                    prs_suc, prs_data, _ = getPlaybackResources(resolved_tid, 0, env, useCookie=cookie, devicetypeid=_g.dtid_web, resource_type=rtype)
                    suc, fr = _ParseStreams(prs_suc, prs_data, webid=True)[:2]
                else:
                    suc, fr = _ParseStreams(*getURLData('catalog/GetPlaybackResources', asin, extra=True, useCookie=True))[:2]
                if not suc:
                    return False, fr
            else:
                fr = ''

            return True, scr_path + ' ' + scr_param.replace('{f}', fr).replace('{u}', videoUrl)

        br_platform = (_g.platform & -_g.platform).bit_length()
        os_paths = [None, ('C:\\Program Files\\', 'C:\\Program Files (x86)\\'), ('/usr/bin/', '/usr/local/bin/'), 'open -a '][br_platform]

        # path(0,win,lin,osx), kiosk, profile, args
        br_config = [[(None, ['Internet Explorer\\iexplore.exe'], '', ''), '-k ', '', ''],
                     [(None, ['Google\\Chrome\\Application\\chrome.exe'],
                       ['google-chrome', 'google-chrome-stable', 'google-chrome-beta', 'chromium-browser'], '"/Applications/Google Chrome.app"'),
                      '--kiosk ', '--user-data-dir=',
                      '--start-maximized --disable-translate --disable-new-tab-first-run --no-default-browser-check --no-first-run '],
                     [(None, ['Mozilla Firefox\\firefox.exe'], ['firefox'], 'firefox'), '', '-profile ', ''],
                     [(None, ['Safari\\Safari.exe'], '', 'safari'), '', '', '']]

        if not cust_br:
            br_path = ''

        if (not _g.platform & _g.OS_OSX) and (not cust_br):
            for path in os_paths:
                for exe_file in br_config[_s.browser][0][br_platform]:
                    if xbmcvfs.exists(OSPJoin(path, exe_file)):
                        br_path = path + exe_file
                        break
                    else:
                        Log(f'Browser {path + exe_file} not found', Log.DEBUG)
                if br_path:
                    break

        if (not xbmcvfs.exists(br_path)) and (not _g.platform & _g.OS_OSX):
            return False, nobr_str

        br_args = br_config[_s.browser][3]
        if kiosk:
            br_args += br_config[_s.browser][1]
        if appdata and br_config[_s.browser][2]:
            br_args += br_config[_s.browser][2] + '"' + OSPJoin(_g.DATA_PATH, str(_s.browser)) + '" '

        if _g.platform & _g.OS_OSX:
            if not cust_br:
                br_path = os_paths + br_config[_s.browser][0][3]
            if br_args.strip():
                br_args = '--args ' + br_args

        br_path += f' {br_args}"{videoUrl}"'

        return True, br_path

    def _getStartupInfo():
        si = subprocess.STARTUPINFO()
        si.dwFlags = subprocess.STARTF_USESHOWWINDOW
        return si

    def _ExtPlayback(videoUrl, asin, isAdult):
        waitsec = int(_s.clickwait)
        waitprepin = int(_s.waitprepin)
        pin = _s.pin
        waitpin = _s.waitpin
        pininput = _s.pininput == 'true'
        fullscr = _s.fullscreen == 'true'
        videoUrl += '&playerDebug=true' if _s.logging else ''

        xbmc.Player().stop()
        # xbmc.executebuiltin('ActivateWindow(busydialog)')

        suc, url = _getCmdLine(videoUrl, asin)
        if not suc:
            _g.dialog.notification(getString(30203), url, xbmcgui.NOTIFICATION_ERROR)
            return

        Log(f'Executing: {url}')
        if _g.platform & _g.OS_WINDOWS:
            process = subprocess.Popen(url, startupinfo=_getStartupInfo())
        else:
            args = shlex.split(url)
            process = subprocess.Popen(args)
            if _g.platform & _g.OS_LE:
                result = 1
                le_deadline = time.time() + 15.0
                while result != 0 and time.time() < le_deadline and not _g.monitor.abortRequested():
                    try:
                        cp = subprocess.run(
                            ['pgrep', 'chrome'],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=2
                        )
                        result = cp.returncode
                    except Exception:
                        break

        if isAdult and pininput:
            if fullscr:
                waitsec *= 0.75
            else:
                waitsec = waitprepin
            sleep(waitsec)
            _Input(keys=list(pin))
            waitsec = waitpin

        if fullscr:
            sleep(waitsec)
            if _s.browser != 0:
                _Input(keys='f')
            else:
                _Input(mousex=-1, mousey=350, click=2)
                xbmc.sleep(500)

        _Input(mousex=9999, mousey=-1)

        # xbmc.executebuiltin('Dialog.Close(busydialog)')
        if _s.hasExtRC:
            return

        myWindow = _window(process, asin)
        myWindow.wait()

    def _AndroidPlayback(asin, streamtype):
        manu = avodapp = ''
        if os.access('/system/bin/getprop', os.X_OK):
            manu = _check_output(['getprop', 'ro.product.manufacturer']).lower()
        if os.access('/system/bin/cmd', os.X_OK):
            avodapp = _check_output(['cmd', 'package', 'list', 'packages', 'com.amazon.avod.thirdpartyclient'])
        elif os.access('/system/bin/pm', os.X_OK):
            avodapp = _check_output(['sh', '-c', 'pm', 'list', 'packages', 'com.amazon.avod.thirdpartyclient'])

        if manu == 'amazon':
            pkg = 'com.fivecent.amazonvideowrapper'
            act = ''
            url = asin
        else:
            burl = _g.BaseUrl.replace('www', 'app' if _g.UsePrimeVideo else 'watch')
            gti = 'gti' if _g.UsePrimeVideo else 'asin'
            pkg = 'com.amazon.avod.thirdpartyclient' if avodapp else 'com.amazon.amazonvideo.livingroom'
            act = 'android.intent.action.VIEW'
            url = f'{burl}/watch?{gti}={asin}'
            if not _g.UsePrimeVideo and avodapp:
                url = f"{_g.BaseUrl}/piv-apk-play?asin={asin}{'&playTrailer=T' if streamtype == 1 else ''}"

        subprocess.Popen(['log', '-p', 'v', '-t', 'Kodi-Amazon', f'Manufacturer: {manu}'])
        subprocess.Popen(['log', '-p', 'v', '-t', 'Kodi-Amazon', f'Starting App: {pkg} Video: {url}'])
        Log(f'Manufacturer: {manu}')
        Log(f'Starting App: {pkg} Video: {url}')

        if _s.logging:
            amaz_pkgs = ''
            if os.access('/system/xbin/su', os.X_OK) or os.access('/system/bin/su', os.X_OK):
                Log('Logcat:\n{}'.format(_check_output(['su', '-c', 'logcat -d | grep -iE "(avod|amazonvideo)'])))
            Log('Properties:\n{}'.format(_check_output(['sh', '-c', 'getprop | grep -iE "(ro.product|ro.build|google)"'])))
            if os.access('/system/bin/cmd', os.X_OK):
                amaz_pkgs = _check_output(['sh', '-c', 'cmd package list packages | grep -i amazon'])
            elif os.access('/system/bin/pm', os.X_OK):
                amaz_pkgs = _check_output(['sh', '-c', 'pm', 'list', 'packages', 'com.amazon'])
            Log(f'Installed Amazon Packages:\n{amaz_pkgs}')

        xbmc.executebuiltin(f'StartAndroidActivity("{pkg}", "{act}", "", "{url}")')

    def _IStreamPlayback(asin, name, streamtype, isAdult, extern):
        from .ages import AgeRestrictions
        mpaa_str = AgeRestrictions().GetRestrictedAges() + getString(30171)

        inputstream_helper = Helper('mpd', drm='com.widevine.alpha')
        if not inputstream_helper.check_inputstream():
            Log('No Inputstream Addon found or activated')
            return False

        # Try Amazon's new PRS playback endpoints first:
        #   VOD / Trailer:  /playback/prs/GetVodPlaybackResources        + /playback/drm-vod/GetWidevineLicense
        #   Live Linear TV: /playback/prs/GetLiveLinearPlaybackResources + /playback/drm-linear/GetWidevineLicense
        #   Live Sports:    /playback/prs/GetLivePlaybackResources       + /playback/drm/GetWidevineLicense
        use_new_prs = False
        playback_envelope = None
        session_handoff_token = ''
        drm_url = ''
        success = False
        data = None

        playback_vars = _getPlaybackVars(preferToken=False)
        if not playback_vars:
            _g.dialog.notification(getString(30203), getString(30200), xbmcgui.NOTIFICATION_ERROR)
            Log('Login error at playback')
            return False
        cookie, req_param, headers, dtid, req_headers = playback_vars

        def _pick_option(options, heading):
            if len(options) > 1:
                opt_labels = [o.get('label') or o.get('tid') or str(idx + 1) for idx, o in enumerate(options)]
                preselect = next((idx for idx, o in enumerate(options) if o.get('selected')), 0)
                sel = _g.dialog.select(heading or name, opt_labels, preselect=preselect)
                if sel < 0:
                    Log(f'Playback stream selection cancelled for {asin}', Log.DEBUG)
                    return None
                Log(f'Selected playback stream: {opt_labels[sel]}', Log.DEBUG)
                return options[sel]
            return options[0] if options else None

        pb_options, pb_heading, pb_notice = getPlaybackOptions(
            asin, streamtype=streamtype, useCookie=cookie
        )
        if pb_notice is not None:
            _g.dialog.notification(getString(30203), pb_notice, xbmcgui.NOTIFICATION_INFO)
            return False

        chosen_opt = None
        if pb_options:
            chosen_opt = _pick_option(pb_options, pb_heading)
            if chosen_opt is None:
                return False
            asin = chosen_opt.get('tid') or asin
            streamtype = chosen_opt.get('streamtype', streamtype)
            # Event container items (e.g. Highlights, Bonusinhalte, alternate courts) have their own titleID
            # without an inline playbackEnvelope -> resolve that specific titleID lazily now
            if not chosen_opt.get('env'):
                sub_opts, sub_heading, _ = getPlaybackOptions(
                    asin, streamtype=streamtype, useCookie=cookie, resolve_only=True
                )
                if sub_opts:
                    sub_opt = _pick_option(sub_opts, sub_heading)
                    if sub_opt is None:
                        return False
                    chosen_opt = sub_opt
                    asin = chosen_opt.get('tid') or asin
                    streamtype = chosen_opt.get('streamtype', streamtype)

        bypassproxy = (not _g.use_mpd_proxy) or (streamtype > 1)
        vMT = ['Feature', 'Trailer', 'LiveStreaming', 'LiveStreaming'][min(streamtype, 3)]
        dRes = 'PlaybackUrls' if streamtype > 1 else 'PlaybackUrls,SubtitleUrls,ForcedNarratives,TransitionTimecodes'
        opt = '&liveManifestType=live&playerType=xp&playerAttributes={"frameRate":"HFR"}&deviceFrameRateOverride=High' if streamtype > 1 else ''

        resolved_tid = asin
        resource_type = None
        if chosen_opt:
            playback_envelope = chosen_opt.get('env') or None
            resolved_tid = chosen_opt.get('tid') or asin
            resource_type = chosen_opt.get('rtype')

        if playback_envelope:
            use_new_prs = True
            prs_proxy = None if bypassproxy else 'gpr'
            prs_attempts = []
            # On Widevine L1 VOD/Trailer, LivingRoomPlayer + Android token unlocks 4K UHD/HDR on GetVodPlaybackResources
            if _s.wvl1_device and streamtype < 2:
                android_vars = _getPlaybackVars(preferToken=True)
                if android_vars and isinstance(android_vars[0], dict):
                    prs_attempts.append((android_vars, 'LivingRoomPlayer'))
            prs_attempts.append((playback_vars, 'WebPlayer'))

            for pvars, cap_fam in prs_attempts:
                p_cookie, p_req_param, p_headers, p_dtid, p_req_headers = pvars
                success, data, drm_url = getPlaybackResources(
                    resolved_tid, streamtype, playback_envelope,
                    useCookie=p_cookie, devicetypeid=p_dtid,
                    proxyEndpoint=prs_proxy, resource_type=resource_type,
                    capability_family=cap_fam,
                )
                if success:
                    cookie, req_param, headers, dtid, req_headers = pvars
                    session_handoff_token = get_key('', data, 'sessionization', 'sessionHandoffToken')
                    Log(f'PRS playback succeeded using {cap_fam} (dtid={p_dtid})', Log.DEBUG)
                    break
                Log(f'PRS playback attempt failed using {cap_fam} (dtid={p_dtid})', Log.WARNING)
        else:
            Log(f'playbackEnvelope unavailable for {asin} (streamtype={streamtype}), falling back to legacy GetPlaybackResources', Log.WARNING)
            # Legacy fallback: try Android token auth first on L1 devices, then cookie auth (e.g. Freevee)
            fallback_modes = [True, False] if _s.wvl1_device and streamtype < 2 else [False]
            for preferTokenToCookie in fallback_modes:
                playback_vars = _getPlaybackVars(preferTokenToCookie)
                if not playback_vars:
                    _g.dialog.notification(getString(30203), getString(30200), xbmcgui.NOTIFICATION_ERROR)
                    Log('Login error at playback')
                    return False
                cookie, req_param, headers, dtid, req_headers = playback_vars

                success, data = getURLData('catalog/GetPlaybackResources', asin, extra=True, vMT=vMT, dRes=dRes, useCookie=cookie, devicetypeid=dtid,
                                           proxyEndpoint=(None if bypassproxy else 'gpr'), opt=opt)
                if success or not isinstance(cookie, dict):
                    break

        mpd, subs, timecodes = _ParseStreams(success, data, retmpd=True, bypassproxy=bypassproxy, webid=dtid == _g.dtid_web, streamtype=streamtype)
        if not mpd:
            _g.dialog.notification(getString(30203), subs, xbmcgui.NOTIFICATION_ERROR)
            return False

        if use_new_prs:
            licURL = drm_url
        else:
            licURL = getURLData('catalog/GetPlaybackResources', asin, devicetypeid=dtid, opt=req_param, extra=True, vMT=vMT, dRes='Widevine2License', retURL=True)

        if _g.use_mpd_proxy and _s.proxyaddress:
            # through the proxy, which logs Amazon's reason when it refuses the license (incl. Downgrade.Sd)
            licURL = f'http://{_s.proxyaddress}/lic/{quote_plus(licURL)}'
        skip = timecodes.get('skipElements') if isinstance(timecodes, dict) else None
        Log(f'Skip Items: {skip}', Log.DEBUG)

        from xbmcaddon import Addon as KodiAddon
        is_version = KodiAddon(_g.is_addon).getAddonInfo('version') if _g.is_addon else '0'

        Log(mpd, Log.DEBUG)

        mpaa_check = _getListItem('MPAA') in mpaa_str + mpaa_str.replace(' ', '') or isAdult
        title = _getListItem('Label')
        thumb = _getListItem('Art(season.poster)')
        if not thumb:
            thumb = _getListItem('Art(tvshow.poster)')
            if not thumb:
                thumb = _getListItem('Art(thumb)')

        if streamtype == 1:
            title += ' (Trailer)'
        if not title:
            title = name

        if mpaa_check and not AgeRestrictions().RequestPin():
            return True

        Log(f'Using {_g.is_addon} Version: {is_version}')
        if not _s.wvl1_device:
            Log('No Widevine L1: ' + ('requesting HD, the license may be refused' if _s.l3_request_hd else 'requesting SD'))

        listitem = xbmcgui.ListItem(label=title, path=mpd)
        if (_g.KodiVersion < 21) and ('adaptive' in _g.is_addon):
            listitem.setProperty('inputstream.adaptive.manifest_type', 'mpd')
        listitem.setArt({'thumb': thumb})
        listitem.setSubtitles(subs)
        listitem.setProperty('inputstream', _g.is_addon)
        listitem.setMimeType('application/dash+xml')
        listitem.setProperty(f'{_g.is_addon}.manifest_headers', urlencode(headers))
        listitem.setContentLookup(False)
        if _s.stream_quality == 0:
            # The default chooser of inputstream.adaptive never updates its bandwidth estimate on
            # Amazon's small segments and stays on the initial low resolution for the whole video
            listitem.setProperty('inputstream.adaptive.stream_selection_type', 'fixed-res')

        if use_new_prs:
            prs_lic_headers = deepcopy(req_headers)
            prs_lic_headers.update({
                'Content-Type': 'text/plain',
                'Accept': '*/*',
            })
            if dtid == _g.dtid_web:
                prs_lic_headers['Origin'] = _g.BaseUrl
                prs_lic_headers['Referer'] = f'{_g.BaseUrl}/'
            if list(map(int, is_version.split('.'))) < [22, 1, 5]:
                lic_body_legacy = json.dumps({
                    'includeHdcpTestKey': True,
                    'playbackEnvelope': playback_envelope,
                    'sessionHandoffToken': session_handoff_token,
                    'licenseChallenge': '__SSM__',
                }, separators=(',', ':'))
                lic_post = quote_plus(lic_body_legacy).replace('__SSM__', 'b{SSM}')
                listitem.setProperty(f'{_g.is_addon}.license_type', 'com.widevine.alpha')
                listitem.setProperty(f'{_g.is_addon}.license_key', f'{licURL}|{urlencode(prs_lic_headers)}|{lic_post}|JBlicense')
            else:
                lic_body = json.dumps({
                    'includeHdcpTestKey': True,
                    'playbackEnvelope': playback_envelope,
                    'sessionHandoffToken': session_handoff_token,
                    'licenseChallenge': '{CHA-B64}',
                }, separators=(',', ':'))
                drm_cfg = {
                    'com.widevine.alpha': {
                        'force_single_session': True,
                        'license': {
                            'server_url': licURL,
                            'req_headers': urlencode(prs_lic_headers),
                            'req_data': base64.b64encode(lic_body.encode('utf-8')).decode('utf-8'),
                            'unwrapper': 'json,base64',
                            'unwrapper_params': {'path_data': 'widevineLicense/license'},
                        }
                    }
                }
                listitem.setProperty('inputstream.adaptive.drm', json.dumps(drm_cfg))
                # On some platforms the audio secure decoder is not supported by ISA, you need to set "check_hdcp" to exclude them
                isa_cfg = {"check_hdcp": "license"}
                listitem.setProperty('inputstream.adaptive.config', json.dumps(isa_cfg))
        elif list(map(int, is_version.split('.'))) < [22, 1, 5]:
            listitem.setProperty(f'{_g.is_addon}.license_type', 'com.widevine.alpha')
            listitem.setProperty(f'{_g.is_addon}.license_key', licURL + req_param)
        else:
            drm_cfg = {'com.widevine.alpha':
                           {'force_single_session': True,
                            'license':
                                {'server_url': licURL,
                                 'req_headers': urlencode(req_headers),
                                 'req_data': base64.b64encode(b'widevine2Challenge={CHA-B64U}').decode('utf-8'),
                                 'unwrapper': 'json,base64',
                                 'unwrapper_params': {'path_data': 'widevine2License/license'}
                                 }
                            }
                       }

            listitem.setProperty('inputstream.adaptive.drm', json.dumps(drm_cfg))
            # On some platforms the audio secure decoder is not supported by ISA, you need to set "check_hdcp" to exclude them
            isa_cfg = {"check_hdcp": "license"}
            listitem.setProperty('inputstream.adaptive.config', json.dumps(isa_cfg))

        player = _AmazonPlayer()
        player.asin = asin
        player.dtid = dtid
        player.cookie = cookie
        player.content = streamtype
        player.extern = extern
        player.resume_asked = resume_asked
        player.kodi_resume = kodi_resume
        player.path = mpd
        player.resolve(listitem)

        starttime = time.time()
        skip_button = _SkipButton()

        while (not _g.monitor.abortRequested()) and player.running:
            if player.isPlayingVideo():
                if not player.isPlayingOwn():
                    # replaced by another video without a stop event: keep the position of ours as resume point
                    player.finished()
                    break
                player.video_lastpos = player.getTime()
                if time.time() > (starttime + player.interval):
                    starttime = time.time()
                    player.updateStream()
                if skip and _s.skip_scene > 0:
                    for elem in skip:
                        st_pos = elem.get('startTimecodeMs')
                        et_pos = (elem.get('endTimecodeMs') - 5000)  # * 0.9 + st_pos
                        btn_type = elem.get('elementType')
                        if st_pos <= (player.video_lastpos * 1000) <= et_pos:
                            skip_button.display(elem)
                        elif skip_button.act_btn == btn_type:
                            skip_button.hide()
            _g.monitor.waitForAbort(1)
        skip_button.hide()
        player.finished(True)
        del player, skip_button
        return True

    def _getPlaybackVars(preferToken=True):
        cookie = MechanizeLogin(preferToken=preferToken)
        req_headers = deepcopy(cookie)
        dtid = _g.dtid_web

        if cookie:
            if isinstance(cookie, dict):
                dtid = _g.dtid_android
                headers = _g.headers_android
            else:
                req_headers = {'Cookie': ';'.join([f'{k}={v}' for k, v in cookie.items()])}
                headers = {'User-Agent': getConfig('UserAgent')}
            req_headers.update({'Content-Type': 'application/octet-stream'})
            req_headers.update(headers)
            req_param = '|' + urlencode(req_headers)
            req_param += '|widevine2Challenge=B{SSM}'
            req_param += '|JBlicense'
            return cookie, req_param, headers, dtid, req_headers
        return False

    isAdult = adultstr == '1'
    amazonUrl = _g.BaseUrl + "/dp/" + (name if _g.UsePrimeVideo else asin)
    videoUrl = f"{amazonUrl}/?autoplay={'trailer' if streamtype == 1 else '1'}"
    extern = not xbmc.getInfoLabel('Container.PluginName').startswith('plugin.video.amazon')
    # Kodi asks "Resume from ..." itself if the selected list item has a position: "resume:true" or the user chose the beginning
    resume_asked = kodi_resume or (xbmc.getCondVisibility('ListItem.IsResumable') and asin in _getListItem('FileNameAndPath'))
    suc = False

    if extern:
        Log('External Call', Log.DEBUG)
    if _s.playmethod == 2 and _g.platform & _g.OS_ANDROID:
        _AndroidPlayback(asin, streamtype)
    elif _s.playmethod == 3:
        suc = _IStreamPlayback(asin, name, streamtype, isAdult, extern)
    elif not _g.platform & _g.OS_ANDROID:
        _ExtPlayback(videoUrl, asin, isAdult)

    if not suc:
        _playDummyVid()


class _window(xbmcgui.WindowDialog):
    def __init__(self, process, asin):
        xbmcgui.WindowDialog.__init__(self)
        self._stopEvent = threading.Event()
        self._pbStart = time.time()
        self._wakeUpThread = threading.Thread(target=self._wakeUpThreadProc, args=(process,))
        self._vidDur = self.getDuration(asin)

    @staticmethod
    def _SetVol(step):
        vol = jsonRPC('Application.GetProperties', 'volume')
        xbmc.executebuiltin(f'SetVolume({vol + step},showVolumeBar)')

    def _wakeUpThreadProc(self, process):
        starttime = time.time()
        while not self._stopEvent.is_set():
            if time.time() > starttime + 60:
                starttime = time.time()
                xbmc.executebuiltin("playercontrol(wakeup)")
            if process:
                process.poll()
                if process.returncode is not None:
                    self.close()
            self._stopEvent.wait(1)

    def wait(self):
        Log('Starting Thread')
        self._wakeUpThread.start()
        self.doModal()
        self._wakeUpThread.join()

    @staticmethod
    def getDuration(asin):
        li_dur = xbmc.getInfoLabel('ListItem.Duration')
        if li_dur:
            if ':' in li_dur:
                return sum(i * int(t) for i, t in zip([1, 60, 3600], reversed(li_dur.split(":"))))
            return int(li_dur) * 60
        else:
            content = getATVData('GetASINDetails', 'ASINList=' + asin)['titles'][0]
            ct, Info = _g.pv.getInfos(content, False)
            return int(Info.get('Duration', 0))

    def close(self):
        Log('Stopping Thread')
        self._stopEvent.set()
        xbmcgui.WindowDialog.close(self)
        watched = xbmc.getInfoLabel('Listitem.PlayCount')
        pBTime = time.time() - self._pbStart
        Log(f'Dur:{self._vidDur} State:{watched} PlbTm:{pBTime}', Log.DEBUG)

        if pBTime > self._vidDur * 0.9 and not watched:
            _playDummyVid()
            Log('Toogle watched state', Log.DEBUG)
            xbmc.executebuiltin('Action(ToggleWatched)')

    def onAction(self, action):
        if not _s.remotectrl:
            return

        ACTION_SELECT_ITEM = 7
        ACTION_PARENT_DIR = 9
        ACTION_PREVIOUS_MENU = 10
        ACTION_PAUSE = 12
        ACTION_STOP = 13
        ACTION_SHOW_INFO = 11
        ACTION_SHOW_GUI = 18
        ACTION_MOVE_LEFT = 1
        ACTION_MOVE_RIGHT = 2
        ACTION_MOVE_UP = 3
        ACTION_MOVE_DOWN = 4
        ACTION_PLAYER_PLAY = 79
        ACTION_NAV_BACK = 92
        KEY_BUTTON_BACK = 275
        ACTION_MOUSE_MOVE = 107

        actionId = action.getId()
        showinfo = action == ACTION_SHOW_INFO
        Log(f'Action: Id:{actionId} ButtonCode:{action.getButtonCode()}')

        if action in [ACTION_SHOW_GUI, ACTION_STOP, ACTION_PARENT_DIR, ACTION_PREVIOUS_MENU, ACTION_NAV_BACK,
                      KEY_BUTTON_BACK, ACTION_MOUSE_MOVE]:
            _Input(keys='{EX}')
        elif action in [ACTION_SELECT_ITEM, ACTION_PLAYER_PLAY, ACTION_PAUSE]:
            _Input(keys='space')
            showinfo = True
        elif action == ACTION_MOVE_LEFT:
            _Input(keys='left')
            showinfo = True
        elif action == ACTION_MOVE_RIGHT:
            _Input(keys='right')
            showinfo = True
        elif action == ACTION_MOVE_UP:
            self._SetVol(+2) if _s.remote_vol else _Input(keys='up')
        elif action == ACTION_MOVE_DOWN:
            self._SetVol(-2) if _s.remote_vol else _Input(keys='down')
        # numkeys for pin input
        elif 57 < actionId < 68:
            strKey = str(actionId - 58)
            _Input(keys=strKey)

        if showinfo:
            _Input(9999, 0)
            xbmc.sleep(500)
            _Input(9999, -1)


class _AmazonPlayer(xbmc.Player):
    def __init__(self):
        super(_AmazonPlayer, self).__init__()
        self.sleeptm = 0.2
        self.video_lastpos = 0
        self.video_totaltime = 0
        self.dbid = 0
        self.dtid = None
        self.asin = ''
        self.cookie = None
        self.interval = 60
        self.running = False
        self.extern = False
        self.resume_asked = False
        self.kodi_resume = False
        self.resume = 0
        self.watched = 0
        self.content = 0
        self.rec_added = False
        self.resumedb = OSPJoin(_g.DATA_PATH, 'resume.db')
        self.sendvp = _s.send_vp
        self.event = 'START'
        self.av_started = False
        self.path = ''

    def isPlayingOwn(self):
        # Only our own video counts: after a failed start another add-on may start its own file,
        # and a video started from a list replaces ours without a stop event
        try:
            playing = self.getPlayingFile()
        except RuntimeError:
            return False
        return playing == self.path or playing.startswith('plugin://plugin.video.amazon')

    def onAVStarted(self):
        if self.isPlayingOwn():
            self.av_started = True
        else:
            Log('Ignoring start of another file', Log.DEBUG)

    def resolve(self, li):
        self.dbid = int('0' + _getListItem('DBID'))
        Log(f'DBID: {self.dbid}')
        if self.kodi_resume:
            # The list can be older than the last viewing on another device. Without an answer Kodi uses the position of the list
            self.resume = self.getAmazonProgress()[0]
        elif not self.resume_asked and not self.checkResume():
            xbmcplugin.setResolvedUrl(_g.pluginhandle, True, xbmcgui.ListItem())
            xbmc.executebuiltin('Container.Refresh')
            return
        if self.resume:
            li.setProperty('resumetime', str(self.resume))
            li.setProperty('totaltime', '1')
            Log(f'Resuming Video at {self.resume}')

        xbmcplugin.setResolvedUrl(_g.pluginhandle, True, li)
        self.running = True
        self.getTimes('Starting Playback')

    def getAmazonProgress(self):
        # Amazon knows the progress of all devices, the local resume point only that of this one.
        # Not for library items, there Kodi drops a position it does not know itself
        if self.sendvp and self.content == 0 and not self.dbid:
            for position, _, watched in getProgress([self.asin]).values():
                return 0 if watched else position, watched
        return 0, False

    def checkResume(self):
        if self.dbid:
            dbtype = _getListItem('DBTYPE')
            result = jsonRPC(f'VideoLibrary.Get{dbtype}Details', 'resume,playcount', {f'{dbtype}id': self.dbid})
            self.resume = int(result[dbtype.lower() + 'details']['resume']['position'])
            self.watched = int(result[dbtype.lower() + 'details']['playcount'])
        if self.watched:
            self.resume = 0
            return True
        # The next items of a playlist start unattended, no question there
        if xbmc.PlayList(xbmc.PLAYLIST_VIDEO).getposition() < 1:
            position, watched = self.getAmazonProgress()
            if watched:
                return True
            if position > 180:
                self.resume = position
        if not self.resume and self.extern:
            self.getResumePoint()
        if self.resume > 180:
            Log('Displaying Resumedialog')
            sel = _g.dialog.contextmenu([getString(12022).format(time.strftime("%H:%M:%S", time.gmtime(self.resume))), getString(12021)])
            if sel > -1:
                self.resume = self.resume if sel == 0 else 0
            else:
                return False
        return True

    def getResumePoint(self):
        # Trailers and live streams share the ASIN of the feature, they must not touch its resume point
        if self.content in (1, 2, 3) or not self.asin:
            return {}
        self.resume = get_resume_point(_g.DATA_PATH, getattr(_g, 'MarketID', 'default'), self.asin)
        return {self.asin: {'resume': self.resume}} if self.resume else {}

    def saveResumePoint(self):
        if self.content in (1, 2, 3) or not self.asin:
            return
        save_resume_point(_g.DATA_PATH, getattr(_g, 'MarketID', 'default'), self.asin, self.video_lastpos, watched=bool(self.watched))

    def onPlayBackEnded(self):
        self._failedBeforeStart()
        self.finished()

    def onPlayBackError(self):
        self._failedBeforeStart()

    def _failedBeforeStart(self):
        # Playback ended before the video started (e.g. no license): stop waiting for it, or getTimes would
        # take the next file that starts for this video and save its position as resume point
        if not self.av_started and self.running:
            Log('Playback ended before the video started', Log.ERROR)
            self.running = False

    def onPlayBackStopped(self):
        self.finished()

    def onPlayBackSeek(self, time, seekOffset):
        cur_sub = jsonRPC('Player.GetProperties', 'currentsubtitle', param={'playerid': 1})
        Log(f'Seeking / Current Subtitle: {cur_sub}', Log.DEBUG)
        if isinstance(cur_sub, dict) and 'index' in cur_sub:
            jsonRPC('Player.SetSubtitle', param={'playerid': 1, 'subtitle': cur_sub['index']})

    def updateStream(self):
        # A trailer would report progress for the feature with the same ASIN
        if not self.asin or self.content == 1:
            return
        perc = (self.video_lastpos * 100) / self.video_totaltime if self.video_lastpos > 0 and self.video_totaltime > 0 else 0
        if 0 < self.sendvp <= perc:
            suc, msg = getURLData('usage/UpdateStream', self.asin, useCookie=self.cookie, devicetypeid=self.dtid, opt=f'&event={self.event}&timecode={self.video_lastpos}')
            self.event = 'PLAY'
            if suc and 'statusCallbackIntervalSeconds' in str(msg):
                self.interval = msg['message']['body']['statusCallbackIntervalSeconds']
        if not self.rec_added and self.video_lastpos > 180 and _s.data_source == 2:
            self.rec_added = True
            _g.pv.updateRecents(self.asin)

    def finished(self, forced=False):
        if self.running and (self.video_lastpos > 0 or forced):
            self.running = False
            self.event = 'STOP'
            self.updateStream()
            if self.video_lastpos > 0 and self.video_totaltime > 0:
                self.watched = 1 if (self.video_lastpos * 100) / self.video_totaltime >= 90 else 0
                self.saveResumePoint()

    def getTimes(self, msg, timeout=60):
        # Give up when playback never starts (e.g. a license error), instead of waiting forever
        deadline = time.time() + timeout
        while self.video_totaltime <= 0:
            if not self.running:
                return
            if time.time() > deadline:
                Log(f'{msg}: playback did not start within {timeout}s', Log.ERROR)
                self.running = False
                return
            sleep(self.sleeptm)
            # a video that was playing before (e.g. a trailer) keeps running until the new one has started
            if self.av_started and self.isPlaying() and self.getTotalTime() >= self.getTime() >= 0:
                self.video_totaltime = self.getTotalTime()
                self.video_lastpos = self.getTime()
        Log(f'{msg}: {self.video_lastpos}/{self.video_totaltime}')


class _SkipButton(xbmcgui.WindowDialog):
    def __init__(self):
        super(_SkipButton, self).__init__()
        x = self.getWidth() - 550
        y = self.getHeight() - 70
        self.skip_button = xbmcgui.ControlButton(x, y, width=500, height=30, label='', textColor='0xFFFFFFFF', focusedColor='0xFFFFA500',
                                                 disabledColor='0xFFFFA500',
                                                 shadowColor='0xFF000000', focusTexture='', noFocusTexture='', alignment=1, font='font14')
        self.act_btn = ''
        self.btn_list = ('SHOW', 'INTRO', 'RECAP', 'INTRO_RECAP')
        self.seek_time = 0
        self.player = _AmazonPlayer()

    @staticmethod
    def has_seek_bug():
        ver = jsonRPC('JSONRPC.Version')['version']
        return list(ver.values()) < [11, 7, 0]

    def display(self, elem):
        if self.act_btn == '' and xbmcgui.getCurrentWindowId() in (12005, 12901):
            self.seek_time = int(elem.get('endTimecodeMs') / 1000) - 4
            self.act_btn = elem.get('elementType')
            autoskip = self.act_btn in self.btn_list[_s.skip_scene - 1]
            langid = 30195 if autoskip else self.btn_list.index(self.act_btn) + 30192
            self.addControl(self.skip_button)
            self.skip_button.setEnabled(autoskip is False)
            self.skip_button.setLabel(getString(langid))
            self.skip_button.setVisible(True)
            self.setFocus(self.skip_button)
            self.show()
            if autoskip:
                sleep(1)
                self.skipScene(1000)

    def hide(self):
        if self.skip_button.getId() > 0:
            self.removeControl(self.skip_button)
        self.act_btn = ''
        self.seek_time = 0
        self.close()

    def onControl(self, control):
        if control.getId() == self.skip_button.getId() and self.player.isPlayingVideo():
            self.skipScene()

    def skipScene(self, wait=0):
        Log(f'Seeking to: {self.seek_time}sec / cur pos {self.player.getTime()}sec', Log.DEBUG)
        self.player.seekTime(self.seek_time)
        sleep(0.75)
        Log(f'Position: {self.player.getTime()}', Log.DEBUG)
        xbmc.sleep(wait)
        self.hide()

    def onAction(self, action):
        if action in [xbmcgui.ACTION_PREVIOUS_MENU, xbmcgui.ACTION_NAV_BACK]:
            self.close()
