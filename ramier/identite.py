"""Identité de ce poste : adresse du serveur, numéro d'appareil, clé Ed25519.

La clé privée est créée ici et ne quitte jamais le poste. Sous Windows elle
est chiffrée par DPAPI (liée au compte Windows : copiée sur un autre compte
ou un autre PC, elle est illisible) ; ailleurs, fichier lisible par le seul
utilisateur.
"""
from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

FICHIER = "identite.json"


# ---------- DPAPI (Windows) ----------

def _dpapi(donnees: bytes, chiffrer: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    tampon = ctypes.create_string_buffer(donnees, len(donnees))
    entree = BLOB(len(donnees), ctypes.cast(tampon, ctypes.POINTER(ctypes.c_char)))
    sortie = BLOB()
    crypt32 = ctypes.windll.crypt32
    fonction = crypt32.CryptProtectData if chiffrer else crypt32.CryptUnprotectData
    ok = fonction(ctypes.byref(entree), None, None, None, None, 0x1, ctypes.byref(sortie))  # UI_FORBIDDEN
    if not ok:
        raise OSError("DPAPI")
    try:
        return ctypes.string_at(sortie.pbData, sortie.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(sortie.pbData)


def _proteger(graine: bytes) -> dict:
    if sys.platform == "win32":
        return {"dpapi": base64.b64encode(_dpapi(graine, True)).decode()}
    return {"brut": base64.b64encode(graine).decode()}


def _deproteger(d: dict) -> bytes:
    if "dpapi" in d:
        return _dpapi(base64.b64decode(d["dpapi"]), False)
    return base64.b64decode(d["brut"])


# ---------- identité ----------

@dataclass
class Identite:
    serveur: str          # https://hote (sans / final)
    appareil: str
    cle: Ed25519PrivateKey

    def signer(self, message: bytes) -> str:
        return base64.b64encode(self.cle.sign(message)).decode()


def nouvelle_cle() -> tuple[Ed25519PrivateKey, str]:
    cle = Ed25519PrivateKey.generate()
    pub = cle.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return cle, base64.b64encode(pub).decode()


def _graine(cle: Ed25519PrivateKey) -> bytes:
    return cle.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())


def enregistrer(dossier: Path, ident: Identite) -> None:
    chemin = Path(dossier) / FICHIER
    tmp = chemin.with_suffix(".tmp")
    donnees = {"serveur": ident.serveur, "appareil": ident.appareil, "cle": _proteger(_graine(ident.cle))}
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(donnees, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, chemin)


def charger(dossier: Path) -> Identite | None:
    chemin = Path(dossier) / FICHIER
    try:
        d = json.loads(chemin.read_text(encoding="utf-8"))
        cle = Ed25519PrivateKey.from_private_bytes(_deproteger(d["cle"]))
        return Identite(d["serveur"], d["appareil"], cle)
    except (OSError, ValueError, KeyError):
        return None


def oublier(dossier: Path) -> None:
    try:
        (Path(dossier) / FICHIER).unlink()
    except OSError:
        pass


def lire_invitation(texte: str) -> tuple[str, str] | None:
    """« https://hote/#CODE » → (https://hote, CODE). Refuse tout ce qui n'est
    pas https (sauf http://127.0.0.1 / localhost, pour les essais)."""
    from urllib.parse import urlsplit
    texte = texte.strip()
    if "#" not in texte:
        return None
    adresse, code = texte.split("#", 1)
    u = urlsplit(adresse)
    local = u.hostname in ("127.0.0.1", "localhost", "::1")
    if not u.hostname or u.username or u.password or (u.scheme != "https" and not (u.scheme == "http" and local)):
        return None
    code = code.strip().upper()
    propre = code.replace("-", "").replace(" ", "")
    if len(propre) != 25 or not all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in propre):
        return None
    base = f"{u.scheme}://{u.netloc}" + u.path.rstrip("/")
    return base, code
