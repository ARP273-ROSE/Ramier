"""Rester prêt à recevoir : démarrage avec Windows et instance unique."""
from __future__ import annotations

import getpass
import hashlib
import json
import sys
from pathlib import Path

from PyQt6 import QtCore, QtNetwork

CLE_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
NOM = "Ramier"


def _commande() -> str:
    script = Path(__file__).resolve().parent.parent / "run.py"
    python = Path(sys.executable)
    sans_console = python.with_name("pythonw.exe")
    return f'"{sans_console if sans_console.exists() else python}" "{script}" --discret'


def disponible() -> bool:
    return sys.platform == "win32"


def definir_demarrage(oui: bool) -> bool:
    """Lance (ou non) Ramier à l'ouverture de session, pour ce compte seulement."""
    if not disponible():
        return False
    import winreg
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CLE_RUN) as k:
            if oui:
                winreg.SetValueEx(k, NOM, 0, winreg.REG_SZ, _commande())
            else:
                try:
                    winreg.DeleteValue(k, NOM)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


class InstanceUnique(QtCore.QObject):
    """Une seule instance par compte et par dossier de données : deux moteurs
    sur le même journal s'écraseraient. Un second lancement passe ses fichiers
    au premier et lui demande de se montrer."""
    demande = QtCore.pyqtSignal(list)

    def __init__(self, dossier: Path, parent=None):
        super().__init__(parent)
        cle = f"{getpass.getuser()}|{Path(dossier).resolve()}"
        self.nom = "ramier-" + hashlib.sha256(cle.encode()).hexdigest()[:24]
        self.serveur: QtNetwork.QLocalServer | None = None

    def deja_lancee(self, fichiers: list[str]) -> bool:
        s = QtNetwork.QLocalSocket()
        s.connectToServer(self.nom)
        if not s.waitForConnected(500):
            return False
        s.write(json.dumps([str(Path(f).resolve()) for f in fichiers]).encode() + b"\n")
        s.waitForBytesWritten(2000)
        ok = s.waitForReadyRead(5000)       # accusé : l'autre instance est bien vivante
        s.disconnectFromServer()
        return ok

    def ecouter(self) -> None:
        self.serveur = QtNetwork.QLocalServer(self)
        self.serveur.setSocketOptions(QtNetwork.QLocalServer.SocketOption.UserAccessOption)
        self.serveur.newConnection.connect(self._connexion)
        if not self.serveur.listen(self.nom):
            QtNetwork.QLocalServer.removeServer(self.nom)   # reste d'un arrêt brutal (Linux)
            self.serveur.listen(self.nom)

    def fermer(self) -> None:
        if self.serveur:
            self.serveur.close()
            self.serveur = None

    def _connexion(self) -> None:
        while self.serveur and (s := self.serveur.nextPendingConnection()):
            s.readyRead.connect(lambda s=s: self._lire(s))
            s.disconnected.connect(s.deleteLater)
            if s.canReadLine():
                self._lire(s)

    def _lire(self, s) -> None:
        if not s.canReadLine():
            return
        try:
            fichiers = json.loads(bytes(s.readLine()))
        except ValueError:
            fichiers = []
        s.write(b"ok\n")
        s.flush()
        self.demande.emit([f for f in fichiers if isinstance(f, str)] if isinstance(fichiers, list) else [])
