"""La fenêtre, hors écran : sans invitation, puis avec un faux serveur (glisser des fichiers → envoyés)."""
import os
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")


CLE = "CQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="       # clé publique X25519 valable


@pytest.fixture(scope="module")
def app():
    from ramier import i18n, style
    i18n.definir_langue("fr")
    a = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    style.appliquer(a)
    return a


def _attendre(app, condition, delai=30):
    fin = time.monotonic() + delai
    while not condition() and time.monotonic() < fin:
        app.processEvents()
        time.sleep(0.02)
    assert condition()


def test_sans_invitation(app, tmp_path):
    from ramier.fenetre import FenetrePrincipale
    w = FenetrePrincipale(tmp_path)
    w.show()
    app.processEvents()
    assert w.moteur is None and not w.b_pause.isEnabled()
    assert "invitation" in w.resume.text()
    w.grab()
    w.close()


def test_envoi_depuis_la_fenetre(app, tmp_path, monkeypatch):
    from test_moteur import FauxServeur

    from ramier import fenetre
    from ramier import identite as I
    cle, _ = I.nouvelle_cle()
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "c" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
    srv = FauxServeur()
    srv.moi = lambda: {"libre": 10**12}
    srv.boite = lambda: {"recoit": False, "fichiers": []}
    monkeypatch.setattr(fenetre, "Client", lambda *a, **k: srv)
    src = tmp_path / "src"
    src.mkdir()
    for i in range(5):
        (src / f"f{i}.txt").write_bytes(os.urandom(1000 * i))
    w = fenetre.FenetrePrincipale(tmp_path)
    w.show()
    w.ajouter([str(src)])
    _attendre(app, lambda: len(srv.recus) == 5 and not w.en_cours)
    w._rafraichir()
    assert w.table.rowCount() == 5
    assert "Tout est envoyé" in w.resume.text()
    _attendre(app, lambda: w._infos_serveur)
    w._annonce_jusqua = 0
    w._rafraichir()
    assert "Connecté" in w.statusBar().currentMessage()
    assert not w.b_pause.isEnabled()
    w.grab()
    w.close()


def test_reception_dans_la_fenetre(app, tmp_path, monkeypatch):
    from test_reception import FausseBoite

    from ramier import fenetre
    from ramier import identite as I
    from ramier import reception
    monkeypatch.setattr(reception, "MARGE_DISQUE", 0)
    cle, _ = I.nouvelle_cle()
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "c" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
    srv = FausseBoite({"Photos/a.jpg": os.urandom(5000), "b.txt": b"x"})
    srv.moi = lambda: {"libre": 10**12}
    monkeypatch.setattr(fenetre, "Client", lambda *a, **k: srv)
    monkeypatch.setattr(fenetre.FenetrePrincipale, "_dossier_reception", lambda self: tmp_path / "recus")
    w = fenetre.FenetrePrincipale(tmp_path)
    w.act_recevoir.setChecked(True)
    w.show()
    _attendre(app, lambda: len(srv.accuses) == 2 and len(w._recus_a_annoncer) == 2)
    _attendre(app, lambda: w.onglets.isTabVisible(1))
    w._rafraichir()
    assert w.table_recus.rowCount() == 2 and "2" in w.onglets.tabText(1)
    assert w.b_nettoyer.isEnabled()
    w._annoncer_recus()
    w._rafraichir()
    assert "2 fichiers reçus" in w.statusBar().currentMessage()
    w._nettoyer()
    assert w.table_recus.rowCount() == 0
    w.close()


def test_instance_unique(app, tmp_path):
    """Un second lancement (autre processus) passe ses fichiers au premier."""
    import subprocess

    from ramier.arriere_plan import InstanceUnique
    a = InstanceUnique(tmp_path)
    assert not a.deja_lancee([])
    a.ecouter()
    recus = []
    a.demande.connect(recus.append)
    code = (f"import sys; sys.path.insert(0, {str(RACINE)!r})\n"
            "from PyQt6.QtCore import QCoreApplication; from ramier.arriere_plan import InstanceUnique\n"
            f"q = QCoreApplication([]); print(InstanceUnique({str(tmp_path)!r}).deja_lancee(['x.txt']))")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    _attendre(app, lambda: p.poll() is not None)
    assert p.stdout.read().strip() == "True"
    assert len(recus) == 1 and recus[0][0].endswith("x.txt")
    a.fermer()
    assert not InstanceUnique(tmp_path).deja_lancee([])


def test_choix_du_destinataire(app, tmp_path, monkeypatch):
    from test_moteur import FauxServeur

    from ramier import fenetre
    from ramier import identite as I
    cle, _ = I.nouvelle_cle()
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "c" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
    srv = FauxServeur()
    dest, pour, recus = [{"id": "d" * 32, "nom": "PC du salon", "cle": CLE}], [], []
    srv.moi = lambda: {"libre": 10**12, "destinataires": dest}
    srv.boite = lambda: {"recoit": False}
    creer, terminer = srv.creer, srv.terminer
    srv.creer = lambda *a: (pour.append(a[4] if len(a) > 4 else ""), creer(*a[:4]))[1]
    srv.terminer = lambda *a: {**terminer(*a), "colis": "e" * 32}
    srv.colis = lambda: [{"id": "e" * 32, "recu": len(recus)}]
    monkeypatch.setattr(fenetre, "Client", lambda *a, **k: srv)
    (tmp_path / "a.txt").write_bytes(b"x")
    w = fenetre.FenetrePrincipale(tmp_path)
    w.show()
    _attendre(app, lambda: w._destinataires)
    boutons, clic = [], []

    def repondre(dlg):
        b = dlg.findChildren(QtWidgets.QPushButton)
        boutons[:] = [x.text() for x in b]
        assert not any(x.isDefault() or x.autoDefault() for x in b)
        b[clic[0]].click()
    monkeypatch.setattr(QtWidgets.QDialog, "exec", repondre)
    dest[0]["cle"] = "B" + CLE[1:]       # autre clé pour le même PC : écarté
    w._verifier_connexion()
    _attendre(app, lambda: not w._destinataires)
    assert "a changé" in w.statusBar().currentMessage()
    dest[0]["cle"] = CLE
    w._verifier_connexion()
    _attendre(app, lambda: w._destinataires)
    clic[:] = [2]                       # Annuler : rien ne part
    w.ajouter([str(tmp_path / "a.txt")])
    assert boutons == ["PC du salon", "Le serveur (depot.exemple.org)", "Annuler"] and not w.moteur.taches
    clic[:] = [0]
    w._ajouter_apres_depot([str(tmp_path / "a.txt")])
    _attendre(app, lambda: w.moteur.bilan()["termines"] == 1)
    w._rafraichir()
    assert pour == ["d" * 32]
    assert "PC du salon" in w.table.item(0, 0).text() and "Attend" in w.table.item(0, 3).text()
    recus.append(1)
    w._verifier_connexion()
    _attendre(app, lambda: "a récupéré" in w.statusBar().currentMessage())
    w._rafraichir()
    assert "Récupéré" in w.table.item(0, 3).text()
    clic[:] = [1]                       # le serveur
    w.ajouter([str(tmp_path / "a.txt")])
    _attendre(app, lambda: w.moteur.bilan()["termines"] == 2)
    assert pour == ["d" * 32, ""]
    assert w._lire_destinataires() == [("d" * 32, "PC du salon", CLE)]   # connus dès le prochain lancement
    dest.clear()                        # droit retiré : plus de question
    w._verifier_connexion()
    _attendre(app, lambda: not w._destinataires)
    boutons.clear()
    w.ajouter([str(tmp_path / "a.txt")])
    assert not boutons
    _attendre(app, lambda: not w.en_cours)
    w.close()


def test_montrer_fichier_selectionne(app, tmp_path, monkeypatch):
    from ramier import fenetre
    lances, ouverts = [], []
    f = tmp_path / "été, photo (2).jpg"
    f.write_bytes(b"x")
    monkeypatch.setattr(fenetre.subprocess, "Popen", lambda c: lances.append(c))
    monkeypatch.setattr(fenetre.QtGui.QDesktopServices, "openUrl", lambda u: ouverts.append(Path(u.toLocalFile())))
    monkeypatch.setattr(fenetre.sys, "platform", "win32")
    fenetre.montrer_fichier(f)
    assert len(lances) == 1 and lances[0].endswith(f'explorer.exe" /select,"{f}"') and not ouverts
    fenetre.montrer_fichier(tmp_path / "disparu.jpg")       # à défaut, son dossier
    assert len(lances) == 1 and ouverts == [tmp_path]
