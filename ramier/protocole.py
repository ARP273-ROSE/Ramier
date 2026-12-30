"""Dialogue avec le serveur Ramier (HTTPS, requêtes signées Ed25519).

Une connexion HTTPS persistante PAR FIL : les fils d'envoi travaillent en
parallèle sans se gêner, et le chiffrement TLS comme le hachage SHA-256
libèrent le GIL, donc chaque fil occupe son propre cœur.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from . import __version__

VIDE = hashlib.sha256(b"").hexdigest()
AGENT = f"Ramier/{__version__}"


class ErreurReseau(Exception):
    """Coupure, délai dépassé, serveur injoignable : on réessaie."""


class ErreurServeur(Exception):
    """Réponse refusée par le serveur (code HTTP + motif)."""

    def __init__(self, statut: int, motif: str):
        super().__init__(f"{statut} {motif}")
        self.statut, self.motif = statut, motif

    @property
    def passagere(self) -> bool:
        # 409 morceau_en_cours, 429, 5xx (dont 502/503/504 d'un relais) : on réessaie
        return self.statut in (408, 409, 425, 429) or self.statut >= 500 and self.statut != 507


def contexte_tls() -> ssl.SSLContext:
    try:
        import reporting
        return reporting.contexte_tls()
    except Exception:
        return ssl.create_default_context()


class Client:
    def __init__(self, serveur: str, identite=None, delai: float = 60.0):
        u = urlsplit(serveur)
        self.https = u.scheme == "https"
        self.hote = u.hostname
        self.port = u.port or (443 if self.https else 80)
        self.prefixe = u.path.rstrip("/")
        self.identite = identite
        self.delai = delai
        self.decalage = 0          # heure serveur - heure locale (s)
        self._local = threading.local()
        self._ctx = contexte_tls() if self.https else None

    # ---------- transport ----------

    def _connexion(self) -> http.client.HTTPConnection:
        c = getattr(self._local, "c", None)
        if c is None:
            if self.https:
                c = http.client.HTTPSConnection(self.hote, self.port, timeout=self.delai, context=self._ctx)
            else:
                c = http.client.HTTPConnection(self.hote, self.port, timeout=self.delai)
            self._local.c = c
        return c

    def fermer(self) -> None:
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None

    def _entetes(self, methode: str, uri: str, contenu: str) -> dict:
        h = {"User-Agent": AGENT, "Accept": "application/json"}
        if self.identite is not None:
            horo = str(int(time.time()) + self.decalage)
            nonce = secrets.token_hex(16)
            msg = f"RAMIER1\n{methode}\n{uri}\n{horo}\n{nonce}\n{contenu}".encode()
            h.update({"X-Ramier-Appareil": self.identite.appareil, "X-Ramier-Horodatage": horo,
                      "X-Ramier-Nonce": nonce, "X-Ramier-Contenu": contenu,
                      "X-Ramier-Signature": self.identite.signer(msg)})
        return h

    def requete(self, methode: str, chemin: str, corps: bytes = b"", contenu: str | None = None,
                delai: float | None = None, _essai: int = 0, brut: bool = False):
        uri = self.prefixe + chemin
        if contenu is None:
            contenu = hashlib.sha256(corps).hexdigest() if corps else VIDE
        h = self._entetes(methode, uri, contenu)
        if corps or methode in ("POST", "PUT"):
            h["Content-Length"] = str(len(corps))
            h["Content-Type"] = "application/octet-stream" if methode == "PUT" else "application/json"
        c = self._connexion()
        try:
            if c.sock is not None:
                c.sock.settimeout(delai or self.delai)
            else:
                c.timeout = delai or self.delai
            c.request(methode, uri, body=corps or None, headers=h)
            r = c.getresponse()
            data = r.read()
            if r.getheader("Connection", "").lower() == "close":
                self.fermer()
        except (OSError, http.client.HTTPException, socket.timeout, ssl.SSLError) as e:
            self.fermer()
            # une connexion persistante fermée par le serveur entre deux
            # requêtes : un seul nouvel essai immédiat, sur une connexion neuve
            if _essai == 0 and isinstance(e, (http.client.RemoteDisconnected, BrokenPipeError,
                                              ConnectionResetError)):
                return self.requete(methode, chemin, corps, contenu, delai, 1, brut)
            raise ErreurReseau(str(e) or type(e).__name__) from e
        if brut and r.status == 200:
            return data, r.getheader("X-Ramier-Contenu", "")
        try:
            rep = json.loads(data) if data else {}
        except ValueError:
            rep = {}
        if r.status >= 400:
            motif = rep.get("erreur") if isinstance(rep, dict) else None
            if motif is None:
                # page d'erreur d'un relais (Cloudflare, proxy) : pas du JSON
                motif = f"http_{r.status}"
            if r.status == 401 and motif == "horloge" and _essai < 2:
                heure = r.getheader("X-Ramier-Heure")
                if heure and heure.isdigit():
                    self.decalage = int(heure) - int(time.time())
                    return self.requete(methode, chemin, corps, contenu, delai, _essai + 1, brut)
            raise ErreurServeur(r.status, motif)
        return rep

    # ---------- API ----------

    def sante(self) -> dict:
        return self.requete("GET", "/v1/sante")

    def appairer(self, code: str, nom: str, cle_publique: str) -> str:
        corps = json.dumps({"code": code, "nom": nom, "cle": cle_publique}).encode()
        return self.requete("POST", "/v1/appairage", corps)["appareil"]

    def moi(self) -> dict:
        return self.requete("GET", "/v1/moi")

    def creer(self, chemin: str, taille: int, morceau: int, modifie: int, pour: str = "") -> dict:
        """pour : identifiant du PC destinataire ("" : le dépôt du serveur)."""
        d = {"chemin": chemin, "taille": taille, "taille_morceau": morceau, "modifie": modifie}
        if pour:
            d["pour"] = pour
        return self.requete("POST", "/v1/envois", json.dumps(d).encode())

    def etat(self, ident: str) -> dict:
        return self.requete("GET", f"/v1/envois/{ident}")

    def morceau(self, ident: str, n: int, donnees: bytes, empreinte: str) -> dict:
        # délai large : un gros morceau sur une ligne montante lente
        return self.requete("PUT", f"/v1/envois/{ident}/{n}", donnees, empreinte, delai=900)

    def terminer(self, ident: str, empreinte: str) -> dict:
        return self.requete("POST", f"/v1/envois/{ident}/fin", json.dumps({"empreinte": empreinte}).encode())

    def annuler(self, ident: str) -> dict:
        return self.requete("DELETE", f"/v1/envois/{ident}")

    def colis(self) -> list:
        """Ce que ce PC a envoyé à d'autres ; « recu » = 0 tant que ça attend."""
        return self.requete("GET", "/v1/colis").get("colis") or []

    def annuler_colis(self, ident: str) -> dict:
        return self.requete("DELETE", f"/v1/colis/{ident}")

    # ---------- réception ----------

    def boite(self) -> dict:
        return self.requete("GET", "/v1/boite")

    def morceau_boite(self, ident: str, n: int) -> tuple[bytes, str]:
        """Rend (octets, empreinte annoncée)."""
        return self.requete("GET", f"/v1/boite/{ident}/{n}", brut=True)

    def recu(self, ident: str) -> dict:
        return self.requete("POST", f"/v1/boite/{ident}/recu", b"{}")


def nom_du_poste() -> str:
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "poste")[:100]
