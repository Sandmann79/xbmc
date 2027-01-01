#!/usr/bin/env python
# -*- coding: utf-8 -*-
import time
from os.path import join as OSPJoin

import xbmcvfs


def getConfig(cfile, defvalue=''):
    cfgfile = OSPJoin(getConfig.configPath, cfile)

    value = ''
    # writeConfig deletes the file for an empty value, so an existing empty file is normally a write in progress
    # (another thread, the service or another invocation): give it up to 0.2 s before returning defvalue
    for _ in range(20):
        if not xbmcvfs.exists(cfgfile):
            break
        f = xbmcvfs.File(cfgfile, 'r')
        value = f.read()
        f.close()
        if value:
            break
        time.sleep(0.01)

    return value if value else defvalue

def writeConfig(cfile, value):
    cfgfile = OSPJoin(writeConfig.configPath, cfile)
    cfglockfile = OSPJoin(writeConfig.configPath, cfile + '.lock')

    if not xbmcvfs.exists(writeConfig.configPath):
        xbmcvfs.mkdirs(writeConfig.configPath)

    while True:
        if not xbmcvfs.exists(cfglockfile):
            l = xbmcvfs.File(cfglockfile, 'w')
            l.write(str(time.time()))
            l.close()
            if value == '':
                xbmcvfs.delete(cfgfile)
            else:
                f = xbmcvfs.File(cfgfile, 'w')
                f.write(value.__str__())
                f.close()
            xbmcvfs.delete(cfglockfile)
            return True
        else:
            l = xbmcvfs.File(cfglockfile)
            modified = float('0'+l.read())
            l.close()
            if time.time() - modified > 0.1:
                xbmcvfs.delete(cfglockfile)

def langSettings(config_id):
    from .common import Globals, Settings
    _g = Globals()
    supported_langs = ['all', 'ar', 'bg', 'ca', 'cmn', 'cs', 'da', 'de', 'en', 'es', 'et', 'fi', 'fr', 'he', 'hi', 'hr', 'hu', 'is', 'it', 'ja',
                       'ko', 'lt', 'lv', 'nb', 'nl', 'pl', 'pt', 'ro', 'ru', 'sk', 'sl', 'sr', 'sv', 'ta', 'te', 'th', 'tr', 'uk', 'vi', 'yue']
    langs = getConfig(config_id, supported_langs[0])
    presel = [supported_langs.index(x) for x in langs.split(',') if x in supported_langs]
    sel = _g.dialog.multiselect('Languages', supported_langs, preselect=presel)

    if not sel is None:
        if len(sel) == 0:
            sel = supported_langs[0]
        elif 0 in sel and len(sel) > 1:
            sel.remove(0)
        langs = ','.join([supported_langs[x] for x in sel])
        writeConfig(config_id, langs)
        setattr(Settings(), config_id, langs)
