"""Moteur d'envoi contre un faux serveur en mémoire (sans réseau ni binaire Go) :
parallélisme, coupures à répétition, erreurs du serveur, annulation, reprise."""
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
from ramier.moteur import ANNULE, ERREUR, TERMINE, Moteur  # noqa: E402
from ramier.protocole import ErreurReseau, ErreurServeur  # noqa: E402

KIO = 1024


class FauxServeur:
    """Mêmes règles que serveur/serveur.go, en mémoire."""

    def __init__(self, pannes=0.0, graine=1):
        self.envois, self.recus, self.verrou = {}, {}, threading.Lock()
        self.pannes, self.alea = pannes, random.Random(graine)
        self.appels = {"morceau": 0}
        self.en_vol = 0
        self.max_en_vol = 0
        self.plein = False

    def _panne(self):
        with self.verrou:
            if self.alea.random() < self.pannes:
                raise ErreurReseau("coupure simulée")

    def creer(self, chemin, taille, morceau, modifie):
        self._panne()
        if self.plein:
            raise ErreurServeur(507, "disque_plein")
        if ".." in chemin:
            raise ErreurServeur(400, "chemin")
        with self.verrou:
            for e in self.envois.values():
                if (e["chemin"], e["taille"], e["morceau"]) == (chemin, taille, morceau):
                    return self._vue(e)
            nb = (taille + morceau - 1) // morceau
            e = {"id": os.urandom(8).hex(), "chemin": chemin, "taille": taille, "morceau": morceau, "nb": nb,
                 "data": bytearray(taille), "h": [None] * nb}
            self.envois[e["id"]] = e
            return self._vue(e)

    def _vue(self, e):
        import base64
        bits = bytearray((e["nb"] + 7) // 8)
        for i, h in enumerate(e["h"]):
            if h:
                bits[i // 8] |= 1 << (i % 8)
        return {"id": e["id"], "nb_morceaux": e["nb"], "taille_morceau": e["morceau"],
                "recus": base64.b64encode(bytes(bits)).decode()}

    def morceau(self, ident, n, donnees, empreinte):
        with self.verrou:
            self.en_vol += 1
            self.max_en_vol = max(self.max_en_vol, self.en_vol)
            self.appels["morceau"] += 1
        try:
            time.sleep(0.002)
            self._panne()
            e = self.envois.get(ident)
            if e is None:
                raise ErreurServeur(404, "envoi_inconnu")
            assert hashlib.sha256(donnees).hexdigest() == empreinte
            e["data"][n * e["morceau"]: n * e["morceau"] + len(donnees)] = donnees
            e["h"][n] = empreinte
            return {"ok": True}
        finally:
            with self.verrou:
                self.en_vol -= 1

    def terminer(self, ident, empreinte):
        self._panne()
        e = self.envois.get(ident)
        if e is None:
            raise ErreurServeur(404, "envoi_inconnu")
        if None in e["h"]:
            raise ErreurServeur(409, "morceaux_manquants")
        h = hashlib.sha256(b"".join(bytes.fromhex(x) for x in e["h"])).hexdigest()
        if h != empreinte:
            raise ErreurServeur(422, "empreinte_finale")
        with self.verrou:
            del self.envois[ident]
            self.recus[e["chemin"]] = bytes(e["data"])
        return {"ok": True, "chemin": e["chemin"]}

    def annuler(self, ident):
        self.envois.pop(ident, None)
        return {"ok": True}


def arbre(dossier: Path, n=25):
    fichiers = {}
    for i in range(n):
        rel = f"lot/sous{i % 3}/f{i}.bin"
        data = os.urandom(random.Random(i).randint(0, 300 * KIO))
        p = dossier / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        fichiers[rel] = data
    return fichiers


def finir(m, limite=60):
    fin = time.monotonic() + limite
    while time.monotonic() < fin:
        b = m.bilan()
        if b["fichiers"] and not b["actif"]:
            return b
        time.sleep(0.01)
    raise AssertionError(m.bilan())


@pytest.mark.parametrize("pannes", [0.0, 0.25])
def test_tout_arrive_intact_meme_avec_des_coupures(tmp_path, pannes, monkeypatch):
    import ramier.moteur as M
    srv = FauxServeur(pannes=pannes)
    fichiers = arbre(tmp_path / "src")
    m = Moteur(srv, tmp_path, paralleles=8, morceau=16 * KIO)
    # pas d'attente réseau réelle dans les essais
    monkeypatch.setattr(M.Moteur, "_echec_reseau", lambda self, travail, detail: (
        setattr(self, "hors_ligne", True), self.verrou.acquire(), self._remettre(travail), self.verrou.release()))
    m.demarrer()
    n, octets = m.ajouter([tmp_path / "src" / "lot"])
    assert n == len(fichiers)
    b = finir(m)
    m.arreter()
    assert b["erreurs"] == 0 and b["fait"] == b["total"] == octets
    assert srv.recus == fichiers
    assert srv.max_en_vol > 1, "aucun parallélisme"


def test_annulation_et_relance(tmp_path):
    srv = FauxServeur()
    (tmp_path / "a.bin").write_bytes(os.urandom(200 * KIO))
    (tmp_path / "b.bin").write_bytes(os.urandom(10))
    m = Moteur(srv, tmp_path, paralleles=2, morceau=16 * KIO)
    m.pause(True)
    m.demarrer()
    m.ajouter([tmp_path / "a.bin", tmp_path / "b.bin"])
    m.annuler(m.taches[0].ident)
    m.pause(False)
    b = finir(m)
    m.arreter()
    assert m.taches[0].etat == ANNULE and m.taches[1].etat == TERMINE
    assert list(srv.recus) == ["b.bin"] and not srv.envois
    assert b["fichiers"] == 1


def test_serveur_plein_puis_debloque(tmp_path):
    srv = FauxServeur()
    srv.plein = True
    (tmp_path / "a.bin").write_bytes(os.urandom(50 * KIO))
    evts = []
    m = Moteur(srv, tmp_path, paralleles=2, morceau=16 * KIO, rappel=lambda e, *a, **k: evts.append(e))
    m.demarrer()
    m.ajouter([tmp_path / "a.bin"])
    fin = time.monotonic() + 5
    while "disque_plein" not in evts and time.monotonic() < fin:
        time.sleep(0.01)
    assert m.bilan()["bloque"] == "disque_plein"
    srv.plein = False
    m.debloquer()
    finir(m)
    m.arreter()
    assert "a.bin" in srv.recus


def test_nom_refuse(tmp_path):
    srv = FauxServeur()
    m = Moteur(srv, tmp_path, paralleles=1)
    (tmp_path / "x").write_bytes(b"1")
    m.ajouter([tmp_path / "x"])
    m.taches[0].dest = "../x"
    m.demarrer()
    finir(m)
    m.arreter()
    assert m.taches[0].etat == ERREUR and m.taches[0].erreur == "err.chemin"


def test_journal_relu_apres_fermeture(tmp_path):
    srv = FauxServeur()
    (tmp_path / "a.bin").write_bytes(os.urandom(100 * KIO))
    m = Moteur(srv, tmp_path, paralleles=1, morceau=16 * KIO)
    m.pause(True)
    m.demarrer()
    m.ajouter([tmp_path / "a.bin"])
    m.arreter()
    m2 = Moteur(srv, tmp_path, paralleles=2, morceau=16 * KIO)
    assert [t.dest for t in m2.taches] == ["a.bin"]
    m2.demarrer()
    finir(m2)
    m2.arreter()
    assert srv.recus["a.bin"] == (tmp_path / "a.bin").read_bytes()
    m3 = Moteur(srv, tmp_path)
    assert m3.taches == [], "un fichier envoyé reste dans le journal"


def test_meme_fichier_pas_deux_fois(tmp_path):
    m = Moteur(FauxServeur(), tmp_path)
    (tmp_path / "a").write_bytes(b"1")
    assert m.ajouter([tmp_path / "a"])[0] == 1
    assert m.ajouter([tmp_path / "a"])[0] == 0
