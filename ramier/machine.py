"""Réglages automatiques selon le PC et la ligne, et discrétion.

Rien à choisir : le nombre de transferts simultanés est cherché en continu en
mesurant le débit, la taille des morceaux en découle, et la mémoire employée
reste une petite part de celle du PC.
"""
from __future__ import annotations

import os
import sys
import threading
import time

MIO = 1 << 20


def memoire_totale() -> int:
    try:
        if sys.platform == "win32":
            import ctypes

            class Etat(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [
                    (n, ctypes.c_ulonglong) for n in ("total", "libre", "tp", "lp", "tv", "lv", "lev")]
            e = Etat()
            e.dwLength = ctypes.sizeof(e)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(e)):
                return int(e.total)
        else:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError):
        pass
    return 4 << 30


class Profil:
    """Ce que ce PC supporte sans gêner son utilisateur."""

    def __init__(self, coeurs: int | None = None, memoire: int | None = None):
        self.coeurs = coeurs or os.cpu_count() or 2
        self.memoire = memoire or memoire_totale()
        self.plafond = max(4, min(16, 2 * self.coeurs))
        self.budget = max(96 * MIO, min(768 * MIO, self.memoire // 16))

    def morceau(self, taille: int, debit_par_envoi: float, minimum: int) -> int:
        """Environ 5 s par morceau : assez gros pour ne pas perdre de temps
        entre deux, assez petit pour ne presque rien refaire après une coupure."""
        voulu = debit_par_envoi * 5 if debit_par_envoi else 8 * MIO
        plafond = min(64 * MIO, self.budget // self.plafond)
        m = 4 * MIO
        while m * 2 <= min(voulu, plafond):
            m *= 2
        while m < minimum and m < 64 * MIO:     # fichier gigantesque : nombre de morceaux limité
            m *= 2
        return m


class Regulateur:
    """Cherche le nombre de transferts simultanés qui donne le meilleur débit."""
    FENETRE = 3.0
    REPOS = 30.0

    def __init__(self, plafond: int, fixe: int | None = None):
        self.plafond = fixe or plafond
        self.fixe = fixe is not None
        self.voulu = fixe or min(4, plafond)
        self.debit = 0.0                # meilleur débit constaté (octets/s)
        self._retenu = self.voulu
        self._cherche = True
        self._prochain = 0.0
        self._octets, self._debut, self._dernier = 0, 0.0, 0.0
        self._verrou = threading.Lock()

    def noter(self, octets: int, t: float | None = None) -> None:
        t = time.monotonic() if t is None else t
        with self._verrou:
            if t - self._dernier > 2.0:         # rien ne passait : mesure à refaire
                self._octets, self._debut = 0, t
            self._dernier = t
            self._octets += octets
            if t - self._debut >= self.FENETRE:
                self._juger(self._octets / (t - self._debut), t)
                self._octets, self._debut = 0, t

    def _juger(self, debit: float, t: float) -> None:
        if self.fixe:
            self.debit = debit
        elif self._cherche:
            if debit > self.debit * 1.07:
                self.debit, self._retenu = debit, self.voulu
                self.voulu = min(self.plafond, self.voulu + 2)
                if self.voulu != self._retenu:
                    return
            self.voulu, self._cherche, self._prochain = self._retenu, False, t + self.REPOS
        else:
            self.debit = 0.7 * self.debit + 0.3 * debit     # la ligne change avec l'heure
            if t >= self._prochain:
                self._cherche = True
                self.voulu = min(self.plafond, self._retenu + 2)

    def coupure(self) -> None:
        """Le réseau a lâché : on repart doucement."""
        if not self.fixe:
            with self._verrou:
                self.voulu = self._retenu = max(2, self.voulu // 2)
                self.debit, self._cherche = 0.0, True


def fil_discret() -> None:
    """Le fil appelant passe après les autres programmes et après la fenêtre."""
    try:
        if sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.GetCurrentThread.restype = ctypes.c_void_p
            k.SetThreadPriority(ctypes.c_void_p(k.GetCurrentThread()), -1)      # BELOW_NORMAL
        elif sys.platform.startswith("linux"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 5)
    except (OSError, AttributeError):
        pass
