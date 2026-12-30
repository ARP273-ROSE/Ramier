"""Chiffrement : aller-retour, et refus de tout ce qui est modifié, tronqué, déplacé ou pour un autre."""
import io
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey  # noqa: E402

from ramier import scelle as S  # noqa: E402

CLE = bytes(range(32))


@pytest.mark.parametrize("n", [0, 1, S.TRAME - 33, S.TRAME - 32, S.TRAME, 3 * S.TRAME - 32, 3 * S.TRAME + 5])
def test_trames(n):
    tete, data = os.urandom(32), os.urandom(n)
    c = b"".join(S.trames(CLE, b"PUT /x", tete, data))
    assert len(c) == S.taille_scellee(32 + n)

    def ouvrir(c, aad=b"PUT /x", maximum=1 << 30):
        return S.ouvrir_trames(io.BytesIO(c).read, CLE, aad, maximum)
    assert ouvrir(c) == tete + data
    abime = bytearray(c)
    abime[len(c) // 2] ^= 1
    for mauvais in (c[:-1], bytes(abime), b"", c + b"x", c[:S.TRAME + 16] if len(c) > S.TRAME + 16 else c[1:]):
        with pytest.raises(S.Altere):
            ouvrir(mauvais)
    with pytest.raises(S.Altere):
        ouvrir(c, b"PUT /y")
    with pytest.raises(S.Altere):
        ouvrir(c, maximum=10)


def test_enveloppe_pour_un_seul():
    a, b = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    d = {"chemin": "Été/film.mkv", "taille": 5, "morceau": 7, "modifie": 9, "cle": S.b64(CLE)}
    e = S.fermer_enveloppe(S.publique(a), d)
    assert S.ouvrir_enveloppe(a, e) == {**d, "cle": CLE}
    court = S.fermer_enveloppe(S.publique(a), {**d, "chemin": "x"})
    assert len(e) == len(court), "la longueur du nom se devine"
    for cle, env in ((b, e), (a, e[:-8]), (a, "x"), (a, "")):
        with pytest.raises(S.Altere):
            S.ouvrir_enveloppe(cle, env)


def test_morceau_a_sa_place():
    c = S.chiffrer_morceau(CLE, 2, 100, 10, b"bonjour", b"h" * 32)
    assert c == S.chiffrer_morceau(CLE, 2, 100, 10, b"bonjour", b"h" * 32), "reprise impossible"
    assert c[:12] != S.chiffrer_morceau(CLE, 2, 100, 10, b"bonsoir", b"i" * 32)[:12]
    assert S.dechiffrer_morceau(CLE, 2, 100, 10, c) == b"bonjour"
    for place in ((3, 100, 10), (2, 101, 10), (2, 100, 11)):
        with pytest.raises(S.Altere):
            S.dechiffrer_morceau(CLE, *place, c)


def test_code_de_securite():
    a = S.publique(X25519PrivateKey.generate())
    assert len(S.code_poste(a)) == 19 and S.code_poste(a) != S.code_poste(CLE)
