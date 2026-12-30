"""Réception contre une fausse boîte d'envoi en mémoire : parallélisme, coupures,
morceaux abîmés, reprise, noms hostiles, rien d'écrasé."""
import hashlib
import os
import random
import sys
import threading
import time
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from ramier import reception as R  # noqa: E402
from ramier.protocole import ErreurReseau, ErreurServeur  # noqa: E402

MORCEAU = 1000


class FausseBoite:
    def __init__(self, fichiers=None, pannes=0.0, abimes=0.0):
        self.fichiers = {}
        self.verrou, self.alea = threading.Lock(), random.Random(3)
        self.pannes, self.abimes = pannes, abimes
        self.accuses, self.servis, self.recoit = [], [], True
        self.lenteur = 0.0
        for chemin, data in (fichiers or {}).items():
            self.poser(chemin, data)

    def poser(self, chemin, data):
        ident = hashlib.sha256(chemin.encode() + data).hexdigest()[:32]
        self.fichiers[ident] = (chemin, data)
        return ident

    def _panne(self):
        with self.verrou:
            if self.alea.random() < self.pannes:
                raise ErreurReseau("coupure simulée")

    def boite(self):
        self._panne()
        return {"recoit": self.recoit, "fichiers": [
            {"id": i, "chemin": c, "taille": len(d), "modifie": 1700000000, "morceau": MORCEAU}
            for i, (c, d) in self.fichiers.items() if i not in self.accuses] if self.recoit else []}

    def morceau_boite(self, ident, n, progres=None):
        time.sleep(self.lenteur)
        self._panne()
        if ident not in self.fichiers:
            raise ErreurServeur(404, "fichier_inconnu")
        d = self.fichiers[ident][1][n * MORCEAU:(n + 1) * MORCEAU]
        self.servis.append((ident, n))
        if progres:
            progres(len(d) // 2)
        with self.verrou:
            if self.alea.random() < self.abimes:
                raise ErreurReseau("réponse altérée")
        return d

    def recu(self, ident):
        self._panne()
        self.accuses.append(ident)
        return {"ok": True}


@pytest.fixture
def lancer(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "MARGE_DISQUE", 0)
    ouverts = []

    def f(boite, **k):
        k.setdefault("periode", 0.05)
        r = R.Recepteur(boite, tmp_path, tmp_path / "recus", **k)
        ouverts.append(r)
        r.demarrer()
        return r
    yield f
    for r in ouverts:
        r.arreter()


def attendre(condition, limite=20):
    fin = time.monotonic() + limite
    while not condition():
        assert time.monotonic() < fin, "pas fini"
        time.sleep(0.01)


def exemples():
    d = {"Vacances/film été.mkv": os.urandom(57_321), "vide.txt": b""}
    d.update({f"Vacances/photos/IMG_{i}.jpg": os.urandom(i * 137) for i in range(40)})
    return d


@pytest.mark.parametrize("pannes,abimes", [(0, 0), (0.15, 0.1)])
def test_tout_arrive_intact(lancer, tmp_path, monkeypatch, pannes, abimes):
    monkeypatch.setattr(R, "max", lambda a, b: b if a == 2.0 else max(a, b), raising=False)   # sans attente entre essais
    fichiers = exemples()
    b = FausseBoite(fichiers, pannes, abimes)
    lancer(b)
    attendre(lambda: len(set(b.accuses)) == len(fichiers))
    for chemin, data in fichiers.items():
        p = tmp_path / "recus" / chemin
        assert p.read_bytes() == data and int(p.stat().st_mtime) == 1700000000
    assert sum(p.is_file() for p in (tmp_path / "recus").rglob("*")) == len(fichiers), "doublon ou reste"


def test_reprise_apres_fermeture(lancer):
    data = os.urandom(60 * MORCEAU)
    b = FausseBoite({"gros.bin": data})
    b.lenteur = 0.02
    r = lancer(b)
    attendre(lambda: len(b.servis) > 15)
    r.arreter()
    deja = len(b.servis)
    assert not (r.destination / "gros.bin").exists()
    r2 = lancer(b)
    attendre(lambda: b.accuses)
    assert len(b.servis) <= 60 + r.regul.plafond, f"{deja} morceaux déjà reçus ont été redemandés"
    assert (r2.destination / "gros.bin").read_bytes() == data
    assert not (r2.destination / R.EN_COURS).exists()


def test_rien_n_est_ecrase(lancer, tmp_path):
    (tmp_path / "recus").mkdir()
    (tmp_path / "recus" / "a.txt").write_bytes(b"a moi")
    b = FausseBoite({"a.txt": b"nouveau"})
    lancer(b)
    attendre(lambda: b.accuses)
    assert (tmp_path / "recus" / "a.txt").read_bytes() == b"a moi"
    assert (tmp_path / "recus" / "a (2).txt").read_bytes() == b"nouveau"


HOSTILES = ["../evade.txt", "/etc/x", "a/../../b", "C:/x", "a\\..\\b", "x:flux", "CON", "a/nul.txt", "fin.", "fin ",
            "", "a//b", ".ramier-en-cours/x", "a\nb", "COM¹.txt", "photo\u202egpj.exe"]
PIEGES = ["desktop.ini", "a/x.LNK", "x.url", "x.scf", "x.library-ms"]


def test_noms_hostiles(lancer, tmp_path):
    assert all(R.chemin_sur(c) is None for c in HOSTILES)
    assert R.chemin_sur("Été/.config/été (2).tar.gz")
    b = FausseBoite({c: b"mal" for c in HOSTILES + PIEGES} | {"bon.txt": b"bien"})
    r = lancer(b)
    attendre(lambda: b.accuses)
    time.sleep(0.2)
    assert [p.name for p in (tmp_path / "recus").rglob("*") if p.is_file()] == ["bon.txt"]
    assert not (tmp_path / "evade.txt").exists()
    assert sum(x.etat == R.R_ERREUR for x in r.receptions.values()) == len(HOSTILES + PIEGES)


@pytest.mark.skipif(sys.platform == "win32", reason="liens symboliques")
def test_lien_plante_dans_le_dossier(lancer, tmp_path):
    (tmp_path / "recus").mkdir()
    (tmp_path / "ailleurs").mkdir()
    (tmp_path / "recus" / "d").symlink_to(tmp_path / "ailleurs")
    b = FausseBoite({"d/x.txt": b"x"})
    r = lancer(b)
    attendre(lambda: any(x.etat == R.R_ERREUR for x in r.receptions.values()))
    assert not list((tmp_path / "ailleurs").iterdir()) and not b.accuses


def test_accuse_perdu_pas_de_doublon(lancer, tmp_path):
    b = FausseBoite({"a.txt": b"x"})
    vrai, essais = b.recu, []

    def recu(ident):
        essais.append(1)
        if len(essais) < 3:
            raise ErreurReseau("coupure")
        return vrai(ident)
    b.recu = recu
    r = lancer(b)
    attendre(lambda: (tmp_path / "recus" / "a.txt").exists() and essais)
    r.arreter()                         # fermé avant que l'accusé soit passé
    lancer(b)
    attendre(lambda: b.accuses)
    assert [p.name for p in (tmp_path / "recus").iterdir()] == ["a.txt"]


def test_disque_plein(lancer, monkeypatch):
    b = FausseBoite({"a.bin": b"x" * 5000})
    monkeypatch.setattr(R, "MARGE_DISQUE", 1 << 60)
    r = lancer(b)
    attendre(lambda: [x.erreur for x in r.receptions.values()] == ["err.pc_plein"])
    assert not b.servis
    monkeypatch.setattr(R, "MARGE_DISQUE", 0)
    r.verifier()
    attendre(lambda: b.accuses)


def test_desactivee_ou_non_autorisee(lancer, tmp_path):
    b = FausseBoite({"a.txt": b"x"})
    r = lancer(b, actif=False)
    attendre(lambda: r.autorise)
    time.sleep(0.2)
    assert not b.servis
    r.activer(True)
    attendre(lambda: b.accuses)
    b2 = FausseBoite({"b.txt": b"x"})
    b2.recoit = False
    r2 = lancer(b2)
    time.sleep(0.3)
    assert not r2.autorise and not b2.servis


def test_retire_du_serveur_en_route(lancer, tmp_path):
    b = FausseBoite({"a.bin": os.urandom(50 * MORCEAU)})
    b.lenteur = 0.02
    r = lancer(b)
    attendre(lambda: len(b.servis) > 5)
    b.fichiers.clear()
    attendre(lambda: not r.receptions)
    b.poser("a.bin", b"v2")
    attendre(lambda: b.accuses)
    assert (tmp_path / "recus" / "a.bin").read_bytes() == b"v2"
