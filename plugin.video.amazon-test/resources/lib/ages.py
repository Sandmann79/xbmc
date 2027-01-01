#!/usr/bin/env python
# -*- coding: utf-8 -*-
import pyxbmct
import secrets
import xbmcgui

from .common import Globals
from .configs import getConfig, writeConfig
from .l10n import getString


class AgeRestrictions:
    """ Provides age restriction settings and retrieval """

    def __init__(self):
        self._g = Globals()
        AgesCfg = {
            'A1PA6795UKMFR9': ['FSK', ('FSK 0', 'FSK 0'), ('FSK 6', 'FSK 6'), ('FSK 12', 'FSK 12'), ('FSK 16', 'FSK 16'), ('FSK 18', 'FSK 18')],
            'A1F83G8C2ARO7P': ['', ('Universal', 'U'), ('Parental Guidance', 'PG'), ('12 and older', '12,12A'), ('15 and older', '15'), ('18 and older', '18')],
            'ATVPDKIKX0DER': ['', ('General Audiences', 'G,TV-G,TV-Y'), ('Family', 'PG,NR,TV-Y7,TV-Y7-FV,TV-PG'), ('Teen', 'PG-13,TV-14'),
                              ('Mature', 'R,NC-17,TV-MA,Unrated,Not rated')],
            'A1VC38T7YXB528': ['', ('全ての観客', 'g'), ('親の指導・助言', 'pg12'), ('R-15指定', 'r15+'), ('成人映画', 'r18+,nr')]
        }
        PinReq = int(getConfig('pin_req', '0'))
        self.Ages = AgesCfg.get(self._g.MarketID, ['', ('', '')])
        self._AgeRating = self.Ages[0]
        self.Ages = self.Ages[1:]
        self._RestrAges = ','.join(a[1] for a in self.Ages[PinReq:]) if getConfig('age_pin') else ''

    def RequestPin(self):
        AgePin = getConfig('age_pin')
        if AgePin:
            pin = self._g.dialog.input('PIN', type=xbmcgui.INPUT_ALPHANUM, option=xbmcgui.ALPHANUM_HIDE_INPUT)
            # compare bytes: compare_digest raises TypeError for str with non-ASCII characters (e.g. an umlaut)
            return secrets.compare_digest((pin or '').encode('utf-8'), AgePin.encode('utf-8'))
        return True

    def GetRestrictedAges(self):
        return self._RestrAges

    def GetAgeRating(self):
        return self._AgeRating

    def Settings(self):
        if self.RequestPin():
            _AgeSettings(getString(30018).split('…')[0]).doModal()


class _AgeSettings(pyxbmct.AddonDialogWindow):
    def __init__(self, title=''):
        self._g = Globals()
        super(_AgeSettings, self).__init__(title)
        self.age_list = [age[0] for age in AgeRestrictions().Ages]
        if len(self.age_list) == 1:
            self._g.dialog.ok(self._g.__plugin__, f'Age Restrictions are currently unavailable in your region (ID {self._g.MarketID}).')
            exit()
        self.pin_req = int(getConfig('pin_req', '0'))
        self.pin = pyxbmct.Edit('', _alignment=pyxbmct.ALIGN_CENTER)
        self.btn_ages = pyxbmct.Button(self.age_list[0 if self.pin_req >= len(self.age_list) else self.pin_req])
        self.btn_save = pyxbmct.Button(getString(30122))
        self.btn_close = pyxbmct.Button(getString(30123))
        self.setGeometry(500, 300, 5, 2)
        self.set_controls()
        self.set_navigation()

    def set_controls(self):
        self.placeControl(pyxbmct.Label(getString(30120), alignment=pyxbmct.ALIGN_CENTER_Y), 1, 0)
        self.placeControl(self.pin, 1, 1)
        self.placeControl(pyxbmct.Label(getString(30121), alignment=pyxbmct.ALIGN_CENTER_Y), 2, 0)
        self.placeControl(self.btn_ages, 2, 1)
        self.placeControl(self.btn_save, 4, 0)
        self.placeControl(self.btn_close, 4, 1)
        self.connect(self.btn_close, self.close)
        self.connect(self.btn_ages, self.select_age)
        self.connect(self.btn_save, self.save_settings)
        self.connect(pyxbmct.ACTION_NAV_BACK, self.close)
        self.pin.setText(getConfig('age_pin'))

    def set_navigation(self):
        self.pin.controlUp(self.btn_save)
        self.pin.controlDown(self.btn_ages)
        self.btn_save.setNavigation(self.btn_ages, self.pin, self.btn_close, self.btn_close)
        self.btn_close.setNavigation(self.btn_ages, self.pin, self.btn_save, self.btn_save)
        self.btn_ages.setNavigation(self.pin, self.btn_save, self.btn_save, self.btn_close)
        self.setFocus(self.pin)

    def save_settings(self):
        writeConfig('age_pin', self.pin.getText().strip())
        writeConfig('pin_req', self.pin_req)
        self.close()

    def select_age(self):
        sel = self._g.dialog.select(getString(30121), self.age_list)
        if sel > -1:
            self.pin_req = sel
            self.btn_ages.setLabel(self.age_list[self.pin_req])
