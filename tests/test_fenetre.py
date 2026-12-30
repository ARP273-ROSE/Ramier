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
    assert "Connecté" in w.statusBar().currentMessage()
    assert not w.b_pause.isEnabled()
    w.grab()
    w.close()
