"""Chiffrement de bout en bout (même format que serveur/scelle.go).

Deux étages, indépendants du TLS :
* poste ↔ serveur : le relais (Cloudflare, proxy) ne voit que des tailles. La
  clé du serveur est vérifiée par l'empreinte que porte le lien d'invitation ;
  chaque session a des clés éphémères, chaque message la sienne.
* PC → PC : le fichier est chiffré avec une clé tirée au hasard, elle-même
  chiffrée (avec le nom et la taille) pour le seul destinataire. Le serveur
  garde des octets qu'il ne peut pas lire.

AES-256-GCM (accéléré par le processeur), X25519, HKDF-SHA-256 : aucune
cryptographie maison, seulement l'assemblage.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TRAME = 256 << 10
SCEAU = 16
SURCOUT_COLIS = 28          # par morceau : nonce + sceau


class Altere(Exception):
    """Données modifiées, tronquées, ou chiffrées pour quelqu'un d'autre."""


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def deriver(secret: bytes, info: str, n: int) -> bytes:
    return HKDF(algorithm=SHA256(), length=n, salt=None, info=("ramier3 " + info).encode()).derive(secret)


def publique(cle: X25519PrivateKey) -> bytes:
    return cle.public_key().public_bytes_raw()


def _echanger(cle: X25519PrivateKey, pub: bytes) -> bytes:
    try:
        return cle.exchange(X25519PublicKey.from_public_bytes(pub))
    except ValueError as e:
        raise Altere("clé") from e


def empreinte_serveur(pub: bytes) -> str:
    """128 bits, portés par le lien d'invitation."""
    return base64.b32encode(hashlib.sha256(b"ramier3 cle" + pub).digest()[:16]).decode().rstrip("=")


def code_poste(pub: bytes) -> str:
    """Code à comparer de vive voix pour vérifier la clé d'un PC."""
    c = base64.b32encode(hashlib.sha256(b"ramier3 poste" + pub).digest()[:10]).decode()
    return "-".join(c[i:i + 4] for i in range(0, 16, 4))


# ---------- trames (poste ↔ serveur) ----------

def taille_scellee(n: int) -> int:
    return n + SCEAU * max(1, (n + TRAME - 1) // TRAME)


def _numero(n: int, derniere: bool) -> bytes:
    return b"\0\0\0" + struct.pack(">Q", n) + (b"\1" if derniere else b"\0")


def trames(cle: bytes, aad: bytes, tete: bytes, donnees=b""):
    """tete + donnees, chiffrés trame par trame, sans recopier les données."""
    g, vue = AESGCM(cle), memoryview(donnees)
    total = len(tete) + len(vue)
    nb = max(1, (total + TRAME - 1) // TRAME)
    for i in range(nb):
        bloc = (tete + bytes(vue[:max(0, TRAME - len(tete))]) if i == 0
                else vue[i * TRAME - len(tete):(i + 1) * TRAME - len(tete)])
        yield g.encrypt(_numero(i, i == nb - 1), bloc, aad)


def ouvrir_trames(lire, cle: bytes, aad: bytes, maximum: int, progres=None) -> bytes:
    """lire(n) rend au plus n octets, b"" à la fin. Tout est authentifié."""
    g, sortie, n = AESGCM(cle), bytearray(), 0

    def bloc() -> bytes:
        parts, reste = [], TRAME + SCEAU
        while reste:
            b = lire(reste)
            if not b:
                break
            parts.append(b)
            reste -= len(b)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    courant = bloc()
    while True:
        suivant = bloc() if len(courant) == TRAME + SCEAU else b""
        try:
            sortie += g.decrypt(_numero(n, not suivant), courant, aad)
        except (InvalidTag, ValueError) as e:
            raise Altere("trame") from e
        if len(sortie) > maximum:
            raise Altere("réponse démesurée")
        if progres:
            progres(len(sortie))
        if not suivant:
            return bytes(sortie)
        courant, n = suivant, n + 1


# ---------- session et appairage ----------

class Session:
    def __init__(self, ident: str, montant: bytes, descend: bytes):
        self.ident, self.montant, self.descend = ident, montant, descend

    @staticmethod
    def ouvrir(echanger, appareil: str, cle_serveur: bytes) -> "Session":
        """echanger(json) → réponse du serveur à POST /v1/session."""
        e = X25519PrivateKey.generate()
        pub = b64(publique(e))
        rep = echanger(json.dumps({"e": pub}).encode())
        try:
            f = base64.b64decode(rep["f"])
            trace = "|".join((rep["session"], appareil, pub, rep["f"], b64(cle_serveur)))
            preuve = base64.b64decode(rep["preuve"])
        except (KeyError, TypeError, ValueError) as x:
            raise Altere("session") from x
        k = deriver(_echanger(e, f) + _echanger(e, cle_serveur), "session|" + trace, 96)
        if not hmac.compare_digest(hmac.digest(k[64:], trace.encode(), "sha256"), preuve):
            raise Altere("le serveur n'a pas prouvé son identité")
        return Session(rep["session"], k[:32], k[32:64])


def sceller_appairage(cle_serveur: bytes, contenu: dict):
    """(corps à envoyer, fonction qui ouvre la réponse)."""
    e = X25519PrivateKey.generate()
    pub = b64(publique(e))
    k = deriver(_echanger(e, cle_serveur), f"appairage|{pub}|{b64(cle_serveur)}", 64)
    boite = AESGCM(k[:32]).encrypt(bytes(12), json.dumps(contenu).encode(), None)

    def ouvrir(rep: dict) -> dict:
        try:
            return json.loads(AESGCM(k[32:]).decrypt(bytes(12), base64.b64decode(rep["boite"]), None))
        except (KeyError, TypeError, ValueError, InvalidTag) as x:
            raise Altere("appairage") from x
    return json.dumps({"e": pub, "boite": b64(boite)}).encode(), ouvrir


# ---------- fichiers de PC à PC ----------

def _cle_enveloppe(secret: bytes, ephemere: bytes, dest: bytes) -> AESGCM:
    return AESGCM(deriver(secret, f"enveloppe|{b64(ephemere)}|{b64(dest)}", 32))


def fermer_enveloppe(dest: bytes, contenu: dict) -> str:
    """Nom, taille et clé du fichier, lisibles du seul destinataire."""
    e = X25519PrivateKey.generate()
    clair = json.dumps(contenu, ensure_ascii=False).encode()
    clair += b" " * (-len(clair) % 256)         # la longueur du nom ne se devine pas
    eph = publique(e)
    return b64(eph + _cle_enveloppe(_echanger(e, dest), eph, dest).encrypt(bytes(12), clair, None))


def ouvrir_enveloppe(cle: X25519PrivateKey, enveloppe: str) -> dict:
    try:
        brut = base64.b64decode(enveloppe)
        eph = brut[:32]
        d = json.loads(_cle_enveloppe(_echanger(cle, eph), eph, publique(cle)).decrypt(bytes(12), brut[32:], None))
        d["cle"] = base64.b64decode(d["cle"])
        if len(d["cle"]) != 32 or not isinstance(d["chemin"], str):
            raise ValueError
        for k in ("taille", "morceau", "modifie"):
            d[k] = int(d[k])
        return d
    except (InvalidTag, ValueError, KeyError, TypeError) as e:
        raise Altere("enveloppe") from e


def _place(n: int, taille: int, morceau: int) -> bytes:
    return f"{n}|{taille}|{morceau}".encode()   # un morceau ne vaut qu'à sa place


def chiffrer_morceau(cle: bytes, n: int, taille: int, morceau: int, donnees: bytes, empreinte: bytes) -> bytes:
    """Nonce tiré du contenu : renvoyer le même morceau redonne les mêmes octets
    (reprise possible), deux contenus différents n'ont jamais le même nonce."""
    nonce = hmac.digest(cle, b"nonce" + struct.pack(">Q", n) + empreinte, "sha256")[:12]
    return nonce + AESGCM(cle).encrypt(nonce, donnees, _place(n, taille, morceau))


def dechiffrer_morceau(cle: bytes, n: int, taille: int, morceau: int, donnees: bytes) -> bytes:
    vue = memoryview(donnees)
    try:
        return AESGCM(cle).decrypt(bytes(vue[:12]), vue[12:], _place(n, taille, morceau))
    except (InvalidTag, ValueError) as e:
        raise Altere("morceau") from e


def nouvelle_cle_fichier() -> bytes:
    return os.urandom(32)
