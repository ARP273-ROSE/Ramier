"""Bout en bout : le vrai serveur (binaire Go) + le moteur du client.

Ignoré si le binaire n'est pas construit (serveur/ramier) : la CI des paquets
ne compile pas le serveur ; il a ses propres tests Go (serveur/*_test.go).
"""
import hashlib
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
BINAIRE = RACINE / "serveur" / "ramier"
pytestmark = pytest.mark.skipif(not BINAIRE.exists() or sys.platform == "win32", reason="serveur non construit")

from ramier import identite as I  # noqa: E402
from ramier.moteur import ERREUR, TERMINE, Moteur  # noqa: E402
from ramier.protocole import Client  # noqa: E402

MIO = 1 << 20


def port_libre():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Serveur:
    def __init__(self, tmp: Path):
        self.depot, self.etat = tmp / "depot", tmp / "etat"
        self.depot.mkdir()
        self.boite = tmp / "boite"
        self.boite.mkdir()
        self.port = port_libre()
        # commandes d'administration de CE serveur (essais lancés en parallèle)
        os.environ["RAMIER_PORT_ADMIN"] = str(port_libre())
        self.url = f"http://127.0.0.1:{self.port}"
        self.p = None

    def demarrer(self):
        env = dict(os.environ, RAMIER_DEPOT=str(self.depot), RAMIER_ETAT=str(self.etat),
                   RAMIER_ECOUTE=f"127.0.0.1:{self.port}", RAMIER_URL_PUBLIQUE=self.url,
                   RAMIER_BOITE=str(self.boite))
        # journal dans un fichier : un tuyau jamais lu se remplit et bloque le serveur
        self.journal = open(self.etat.parent / "serveur.log", "ab")
        self.p = subprocess.Popen([str(BINAIRE), "serveur"], env=env, stdout=self.journal, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + "/v1/sante", timeout=1)
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("serveur muet")

    def arreter(self):
        self.p.kill()
        self.p.wait()

    def inviter(self, *options) -> str:
        sortie = subprocess.run([str(BINAIRE), "inviter", "essai", "1h", *options], capture_output=True, text=True, check=True).stdout
        return [ligne.strip() for ligne in sortie.splitlines() if ligne.strip().startswith("http")][0]


@pytest.fixture
def serveur(tmp_path):
    s = Serveur(tmp_path)
    s.demarrer()
    yield s
    s.arreter()


def appairer(serveur, dossier, *options):
    base, code = I.lire_invitation(serveur.inviter(*options))
    I.enregistrer(dossier, I.appairer(base, code, "essai"))
    return I.charger(dossier)


def fabriquer(dossier: Path) -> dict:
    """Une arborescence : un gros fichier, 40 petits, un vide, des noms accentués."""
    fichiers = {"Vacances/film été.mkv": os.urandom(37 * MIO + 777),
                "Vacances/vide.txt": b""}
    for i in range(40):
        fichiers[f"Vacances/photos/IMG_{i:04}.jpg"] = os.urandom(1000 + i * 5000)
    for rel, data in fichiers.items():
        p = dossier / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return fichiers


def attendre(moteur, limite=60):
    fin = time.monotonic() + limite
    while time.monotonic() < fin:
        b = moteur.bilan()
        if b["fichiers"] and b["termines"] + b["erreurs"] == b["fichiers"]:
            return b
        time.sleep(0.05)
    raise AssertionError(f"pas fini : {moteur.bilan()}")


def verifier(serveur, fichiers):
    for rel, data in fichiers.items():
        p = serveur.depot / rel
        assert p.exists(), rel
        assert hashlib.sha256(p.read_bytes()).digest() == hashlib.sha256(data).digest(), rel
    assert not list((serveur.depot / ".ramier-en-cours").glob("*.part"))


def test_envoi_dossier_parallele(serveur, tmp_path):
    ident = appairer(serveur, tmp_path)
    src = tmp_path / "src"
    fichiers = fabriquer(src)
    m = Moteur(Client(ident.serveur, ident), tmp_path, paralleles=6, morceau=2 * MIO)
    m.demarrer()
    n, octets = m.ajouter([src / "Vacances"])
    assert n == len(fichiers) and octets == sum(len(d) for d in fichiers.values())
    b = attendre(m)
    m.arreter()
    assert b["erreurs"] == 0
    verifier(serveur, fichiers)


def test_coupure_serveur_puis_reprise(serveur, tmp_path):
    """Le serveur meurt en plein envoi puis revient : le moteur attend et finit."""
    ident = appairer(serveur, tmp_path)
    src = tmp_path / "src"
    gros = os.urandom(60 * MIO)
    (src).mkdir()
    (src / "gros.bin").write_bytes(gros)
    m = Moteur(Client(ident.serveur, ident, delai=5), tmp_path, paralleles=4, morceau=MIO)
    m.demarrer()
    m.ajouter([src / "gros.bin"])
    while m.bilan()["fait"] < 10 * MIO:
        time.sleep(0.01)
    serveur.arreter()
    time.sleep(1.5)
    assert m.bilan()["hors_ligne"]
    serveur.demarrer()
    b = attendre(m, 120)
    m.arreter()
    assert b["erreurs"] == 0
    verifier(serveur, {"gros.bin": gros})


def test_application_fermee_puis_relancee(serveur, tmp_path):
    """Fermeture en plein envoi : au lancement suivant, seuls les morceaux manquants repartent."""
    ident = appairer(serveur, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    gros = os.urandom(40 * MIO)
    (src / "gros.bin").write_bytes(gros)
    m = Moteur(Client(ident.serveur, ident), tmp_path, paralleles=4, morceau=MIO)
    m.demarrer()
    m.ajouter([src / "gros.bin"])
    while m.bilan()["fait"] < 15 * MIO:
        time.sleep(0.01)
    m.arreter()
    deja = m.bilan()["fait"]
    # « relance » : nouveau moteur, même dossier de données
    m2 = Moteur(Client(ident.serveur, ident), tmp_path, paralleles=4, morceau=MIO)
    assert len(m2.taches) == 1
    m2.demarrer()
    envoyes = []
    orig = m2.client.morceau
    m2.client.morceau = lambda *a: (envoyes.append(a[1]), orig(*a))[1]
    b = attendre(m2)
    m2.arreter()
    assert b["erreurs"] == 0
    assert len(envoyes) <= 40 - deja // MIO + 4, "des morceaux déjà reçus sont repartis"
    verifier(serveur, {"gros.bin": gros})


def test_fichier_modifie_pendant_l_envoi(serveur, tmp_path):
    ident = appairer(serveur, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    f = src / "change.bin"
    f.write_bytes(os.urandom(20 * MIO))
    m = Moteur(Client(ident.serveur, ident), tmp_path, paralleles=2, morceau=MIO)
    orig = m.client.morceau
    m.client.morceau = lambda *a: (time.sleep(0.05), orig(*a))[1]   # assez lent pour modifier en route
    m.demarrer()
    m.ajouter([f])
    while m.bilan()["fait"] < 3 * MIO:
        time.sleep(0.005)
    nouveau = os.urandom(20 * MIO)
    f.write_bytes(nouveau)
    os.utime(f, ns=(time.time_ns(), time.time_ns() + 10**9))
    b = attendre(m)
    m.arreter()
    assert b["erreurs"] == 0
    verifier(serveur, {"change.bin": nouveau})


def test_appareil_revoque(serveur, tmp_path):
    ident = appairer(serveur, tmp_path)
    subprocess.run([str(BINAIRE), "revoquer", ident.appareil], check=True, capture_output=True)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_bytes(b"x")
    evenements = []
    m = Moteur(Client(ident.serveur, ident), tmp_path, rappel=lambda e, *a, **k: evenements.append(e))
    m.demarrer()
    m.ajouter([src / "a.txt"])
    fin = time.monotonic() + 10
    while "identite" not in evenements and time.monotonic() < fin:
        time.sleep(0.05)
    m.arreter()
    assert m.bilan()["bloque"] == "identite"
    assert not (serveur.depot / "a.txt").exists()


def test_reception_avec_coupure(serveur, tmp_path):
    """Boîte d'envoi → PC, le serveur mourant en route ; le fichier attend 20 s
    (peut-être encore en cours de copie) avant d'être proposé."""
    from ramier.reception import Recepteur
    fichiers = fabriquer(serveur.boite)
    ident = appairer(serveur, tmp_path, "boite")
    r = Recepteur(Client(ident.serveur, ident, delai=5), tmp_path, tmp_path / "recus", periode=1)
    r.demarrer()
    fin = time.monotonic() + 60
    while not any(x.confirmes for x in r.receptions.values()) and time.monotonic() < fin:
        time.sleep(0.005)
    serveur.arreter()
    time.sleep(0.5)
    serveur.demarrer()
    def accuses():
        return subprocess.run([str(BINAIRE), "boite"], capture_output=True, text=True).stdout.count("récupéré le")
    while accuses() < len(fichiers) and time.monotonic() < fin:
        time.sleep(0.2)
    r.arreter()
    assert accuses() == len(fichiers)
    for rel, data in fichiers.items():
        assert (tmp_path / "recus" / rel).read_bytes() == data, rel
    assert sum(p.is_file() for p in (tmp_path / "recus").rglob("*")) == len(fichiers)


def test_d_un_pc_a_l_autre(serveur, tmp_path):
    """Envoi destiné à un autre PC : lui seul le reçoit, l'expéditeur le sait
    (même après avoir fermé Ramier), le serveur n'en garde rien."""
    from ramier.moteur import DEPOSE
    from ramier.reception import Recepteur
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    exp, dst = appairer(serveur, a), appairer(serveur, b, "reception")
    subprocess.run([str(BINAIRE), "droit", exp.appareil, "expedition", "oui"], check=True, capture_output=True)
    (serveur.boite / "pas pour lui.txt").write_bytes(b"x")
    fichiers = fabriquer(tmp_path / "src")
    c = Client(exp.serveur, exp)
    (d,) = c.moi()["destinataires"]
    assert (d["id"], d["nom"]) == (dst.appareil, "essai") and Client(dst.serveur, dst).moi()["destinataires"] == []
    m = Moteur(c, a, paralleles=6, morceau=2 * MIO)
    m.demarrer()
    m.ajouter([tmp_path / "src" / "Vacances"], d["id"], d["nom"], d["cle"])
    assert attendre(m)["erreurs"] == 0
    m.suivre_colis()
    assert {t.etat for t in m.taches} == {DEPOSE}
    # un colis repris avant d'être récupéré n'arrive pas
    repris = next(t for t in m.taches if t.dest.endswith("IMG_0007.jpg"))
    m.annuler(repris.ident)
    fin = time.monotonic() + 10
    while len(c.colis()) == len(fichiers) and time.monotonic() < fin:
        time.sleep(0.05)
    m.arreter()
    del fichiers["Vacances/photos/IMG_0007.jpg"]
    r = Recepteur(Client(dst.serveur, dst), b, b / "recus", periode=0.5)
    r.demarrer()
    while not all(x["recu"] for x in c.colis()) and time.monotonic() < fin + 20:
        time.sleep(0.1)
    r.arreter()
    for rel, data in fichiers.items():
        assert (b / "recus" / rel).read_bytes() == data, rel
    assert sum(p.is_file() for p in (b / "recus").rglob("*")) == len(fichiers)
    evenements = []
    m2 = Moteur(c, a, rappel=lambda e, *x, **k: evenements.append(e))     # Ramier relancé
    assert len(m2.taches) == len(fichiers) and not m2.bilan()["actif"]
    m2.suivre_colis()
    assert {t.etat for t in m2.taches} == {TERMINE} and evenements == ["recupere"] * len(fichiers)
    assert not list((serveur.depot / ".ramier-en-cours").iterdir()) and not (serveur.depot / "Vacances").exists()
