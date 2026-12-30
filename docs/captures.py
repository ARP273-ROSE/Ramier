"""Fabrique les captures du manuel, sans écran : QT_QPA_PLATFORM=offscreen python docs/captures.py

Faux serveur en mémoire (celui des tests), ralenti pour montrer un envoi en
cours ; fichiers d'exemple fictifs créés dans un dossier jetable.
"""
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ICI = Path(__file__).resolve().parent
sys.path.insert(0, str(ICI.parent))
sys.path.insert(0, str(ICI.parent / "tests"))

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ramier import fenetre, style  # noqa: E402
from ramier import identite as I  # noqa: E402
from ramier.i18n import definir_langue, tr  # noqa: E402
from ramier import reception  # noqa: E402
from test_moteur import FauxServeur  # noqa: E402
from test_reception import FausseBoite  # noqa: E402

MIO = 1 << 20


def attendre(app, secondes):
    fin = time.time() + secondes
    while time.time() < fin:
        app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 50)
        time.sleep(0.01)


def exemples(dossier: Path):
    noms = {"Vacances 2026/Vidéo du mariage.mp4": 900, "Vacances 2026/Photos/IMG_2041.jpg": 6,
            "Vacances 2026/Photos/IMG_2042.jpg": 5, "Vacances 2026/Photos/IMG_2043.jpg": 7,
            "Vacances 2026/Photos/IMG_2044.jpg": 6, "Vacances 2026/Montage final.mkv": 400,
            "Vacances 2026/Notes.txt": 0}
    for rel, mio in noms.items():
        p = dossier / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            f.truncate(mio * MIO + 12345)


def main():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    style.appliquer(app)
    for lg in ("fr", "en"):
        definir_langue(lg)
        tmp = Path(tempfile.mkdtemp(prefix="ramier-captures-"))
        exemples(tmp / "src")

        # 1. invitation (premier lancement)
        w = fenetre.FenetrePrincipale(tmp)
        w.resize(1000, 640)
        w.show()
        attendre(app, 0.3)
        w.grab().save(str(ICI / f"capture_vide-{lg}.png"))

        def montrer(dlg, lg=lg):
            champ = dlg.findChild(QtWidgets.QLineEdit)
            champ.setText("https://depot.exemple.org/#K7Q2M-ZP4XA-9WD3T-HR6NB-E5YLC.Q2WX7RTB4MNA6KJD3PZC5VHYLE")
            dlg.show()
            attendre(app, 0.3)
            dlg.grab().save(str(ICI / f"capture_invitation-{lg}.png"))
            return 0

        QtWidgets.QDialog.exec = montrer
        w.demander_invitation()
        w.close()

        # 2. envoi en cours, puis terminé
        cle, _ = I.nouvelle_cle()
        I.enregistrer(tmp, I.Identite("https://depot.exemple.org", "d" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
        srv = FauxServeur()
        srv.moi = lambda: {"libre": 7_400_000_000_000}
        srv.boite = lambda: {"recoit": False, "fichiers": []}
        lent = srv.morceau
        srv.morceau = lambda *a: (time.sleep(0.9), lent(*a))[1]
        fenetre.Client = lambda *a, **k: srv
        w = fenetre.FenetrePrincipale(tmp)
        w.resize(1000, 640)
        w.show()
        w.ajouter([str(tmp / "src" / "Vacances 2026")])
        attendre(app, 4)
        w.grab().save(str(ICI / f"capture_envoi-{lg}.png"))
        srv.morceau = lent
        while w.en_cours:
            attendre(app, 0.2)
        attendre(app, 0.8)
        w.grab().save(str(ICI / f"capture_fini-{lg}.png"))
        w.moteur.arreter()
        w.close()

        # 3. envoi à un autre PC
        def expediteur(nom, lg=lg):
            s = FauxServeur()
            s.moi = lambda: {"libre": 7_400_000_000_000, "destinataires": [{"id": "e" * 32, "nom": nom,
                                                                            "cle": "CQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}]}
            s.boite = lambda: {"recoit": False, "fichiers": []}
            creer, fin = s.creer, s.terminer
            s.creer = lambda *a: creer(*a[:4])
            s.terminer = lambda i, h: {**fin(i, h), "colis": i}
            s.colis = lambda: [{"id": t.colis, "recu": int("2041" in t.dest or "2042" in t.dest)}
                               for t in w.moteur.taches if t.colis]
            return s

        srv = expediteur({"fr": "PC du salon", "en": "Living room PC"}[lg])
        fenetre.Client = lambda *a, **k: srv
        w = fenetre.FenetrePrincipale(tmp)
        w.resize(1000, 640)
        w.show()
        attendre(app, 0.5)

        def question(dlg, lg=lg):
            dlg.show()
            attendre(app, 0.3)
            dlg.grab().save(str(ICI / f"capture_question-{lg}.png"))
            dlg.findChildren(QtWidgets.QPushButton)[0].click()
            return 1

        QtWidgets.QDialog.exec = question
        w.ajouter([str(tmp / "src" / "Vacances 2026" / "Photos")])
        while w.en_cours:
            attendre(app, 0.2)
        w._verifier_connexion()
        attendre(app, 1.0)
        w._annonce_jusqua = 0
        w._rafraichir()
        w.grab().save(str(ICI / f"capture_destinataire-{lg}.png"))
        w._arreter_moteurs()
        w.close()
        for f in ("journal.json",):
            (tmp / f).unlink(missing_ok=True)

        # 4. réception
        boite = FausseBoite({"Photos de Noël/IMG_3107.jpg": b"x" * 5_200_000,
                             "Photos de Noël/IMG_3108.jpg": b"y" * 6_100_000,
                             "Film de famille.mkv": b"z" * 80_000_000})
        boite.moi = srv.moi
        morceau = 2_000_000
        boite.boite = lambda: {"recoit": True, "morceau": morceau, "fichiers": [
            {"id": i, "chemin": c, "taille": len(d), "modifie": 1_700_000_000}
            for i, (c, d) in boite.fichiers.items() if i not in boite.accuses]}

        def servir(ident, n):
            time.sleep(0.45)
            d = boite.fichiers[ident][1][n * morceau:(n + 1) * morceau]
            return d, hashlib.sha256(d).hexdigest()

        boite.morceau_boite = servir
        fenetre.Client = lambda *a, **k: boite
        fenetre.FenetrePrincipale._dossier_reception = lambda self, t=tmp: t / "recus"
        reception.MARGE_DISQUE = 0
        w = fenetre.FenetrePrincipale(tmp)
        w.resize(1000, 640)
        w.show()
        w.onglets.setCurrentIndex(1)
        attendre(app, 2.6)
        w.onglets.setCurrentIndex(1)
        nom = {"fr": "Reçus de Ramier", "en": "Received by Ramier"}[lg]
        w.minuteur.stop()
        w._rafraichir()
        w.l_reception.setText(tr("recep.dossier", dossier="D:\\" + nom))
        w.grab().save(str(ICI / f"capture_reception-{lg}.png"))
        w._arreter_moteurs()
        w.recepteur = w.moteur = None
        w.close()
        print(lg, "ok")


if __name__ == "__main__":
    main()
