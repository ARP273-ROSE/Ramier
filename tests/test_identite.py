"""Identité du poste : invitation lue sans ambiguïté, clé gardée et relue, signature au format du serveur."""
import base64
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey  # noqa: E402

from ramier import identite as I  # noqa: E402
from ramier.protocole import Client  # noqa: E402


def test_lire_invitation():
    assert I.lire_invitation("  https://depot.exemple.org/#abcde-fghij-klmno-pqrst-uvwxy.abcdefghijklmnopqrstuvwxyz \n") == \
        ("https://depot.exemple.org", "ABCDE-FGHIJ-KLMNO-PQRST-UVWXY.ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    assert I.lire_invitation("http://127.0.0.1:8080/#ABCDEFGHIJKLMNOPQRSTUVWXY.ABCDEFGHIJKLMNOPQRSTUVWXYZ")[0] == "http://127.0.0.1:8080"
    for mauvais in ("http://depot.exemple.org/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY.ABCDEFGHIJKLMNOPQRSTUVWXYZ",   # http hors local
                    "https://depot.exemple.org/ABCDE",                            # pas de #
                    "https://a@depot.exemple.org/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY.ABCDEFGHIJKLMNOPQRSTUVWXYZ",  # identifiants dans l'adresse
                    "https://depot.exemple.org/#ABCDE-FGHIJ.ABCDEFGHIJKLMNOPQRSTUVWXYZ",                     # code trop court
                    "https://depot.exemple.org/#ABCDE-FGHIJ-KLMNO-PQRST-UVWX1.ABCDEFGHIJKLMNOPQRSTUVWXYZ",   # hors base32
                    "https://depot.exemple.org/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY",   # sans empreinte du serveur
                    "ftp://depot.exemple.org/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY.ABCDEFGHIJKLMNOPQRSTUVWXYZ", ""):
        assert I.lire_invitation(mauvais) is None, mauvais


def test_cle_enregistree_puis_relue(tmp_path):
    cle, pub = I.nouvelle_cle()
    I.enregistrer(tmp_path, I.Identite("https://depot.exemple.org", "a" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
    relue = I.charger(tmp_path)
    assert relue.appareil == "a" * 32 and relue.serveur == "https://depot.exemple.org"
    sig = base64.b64decode(relue.signer(b"message"))
    Ed25519PublicKey.from_public_bytes(base64.b64decode(pub)).verify(sig, b"message")
    if sys.platform != "win32":
        assert (tmp_path / I.FICHIER).stat().st_mode & 0o077 == 0, "clé lisible par d'autres comptes"
    I.oublier(tmp_path)
    assert I.charger(tmp_path) is None


def test_fichier_abime(tmp_path):
    (tmp_path / I.FICHIER).write_text("{pas du json", encoding="utf-8")
    assert I.charger(tmp_path) is None


def test_entetes_signes():
    """Même message que celui vérifié par le serveur (serveur/auth.go)."""
    cle, pub = I.nouvelle_cle()
    c = Client("https://depot.exemple.org/sous", I.Identite("https://depot.exemple.org/sous", "b" * 32, cle, I.X25519PrivateKey.generate(), b"s" * 32))
    h = c._entetes("PUT", "/sous/v1/envois/x/3", "e" * 64, "f" * 32)
    msg = f"RAMIER1\nPUT\n/sous/v1/envois/x/3\n{h['X-Ramier-Horodatage']}\n{h['X-Ramier-Nonce']}\n{'e' * 64}".encode()
    Ed25519PublicKey.from_public_bytes(base64.b64decode(pub)).verify(base64.b64decode(h["X-Ramier-Signature"]), msg)
    assert len(h["X-Ramier-Nonce"]) == 32 and h["X-Ramier-Appareil"] == "b" * 32
