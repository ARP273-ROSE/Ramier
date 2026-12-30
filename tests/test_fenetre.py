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
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "c" * 32, cle))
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
    _attendre(app, lambda: len(srv.recus) == 5)
    w._rafraichir()
    assert w.table.rowCount() == 5
    assert "Tout est envoyé" in w.resume.text()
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
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "c" * 32, cle))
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
