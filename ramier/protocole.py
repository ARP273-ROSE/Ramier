"""Dialogue avec le serveur Ramier (HTTPS, requêtes signées Ed25519, contenu scellé).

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

from . import __version__, scelle

VIDE = hashlib.sha256(b"").hexdigest()
AGENT = f"Ramier/{__version__}"


REPONSE_MAX = 80 << 20      # un morceau fait 64 Mio au plus
ERREUR_MAX = 64 << 10
DUREE_SESSION = 12 * 3600


class ErreurReseau(Exception):
    """Coupure, délai dépassé, serveur injoignable : on réessaie."""


class _Coupee(ErreurReseau):
    pass


class Abandon(Exception):
    """Levée par une fonction de progression pour arrêter un transfert."""


class ErreurServeur(Exception):
    """Réponse refusée par le serveur (code HTTP + motif)."""

    def __init__(self, statut: int, motif: str):
        super().__init__(f"{statut} {motif}")
        self.statut, self.motif = statut, motif

    @property
    def passagere(self) -> bool:
        # 409 morceau_en_cours, 429, 5xx (dont 502/503/504 d'un relais) : on réessaie
        # « scelle » : octets abîmés en route, ou session renouvelée entre-temps
        if self.motif in ("scelle", "http_400", "http_403"):
            return True
        return self.statut in (408, 409, 425, 429) or self.statut >= 500 and self.statut != 507


def contexte_tls() -> ssl.SSLContext:
    try:
        import reporting
        return reporting.contexte_tls()
    except Exception:
        return ssl.create_default_context()


def _suivre(blocs, total: int, progres):
    fait = 0
    for b in blocs:
        yield b                     # rendu la main : le bloc est parti
        fait += len(b)
        if progres:
            progres(min(total, fait))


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
        self._ses: scelle.Session | None = None
        self._ses_depuis = 0.0
        self._verrou_session = threading.RLock()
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

    def _entetes(self, methode: str, uri: str, contenu: str, nonce: str) -> dict:
        h = {"User-Agent": AGENT, "Accept": "application/json"}
        if self.identite is not None:
            horo = str(int(time.time()) + self.decalage)
            msg = f"RAMIER1\n{methode}\n{uri}\n{horo}\n{nonce}\n{contenu}".encode()
            h.update({"X-Ramier-Appareil": self.identite.appareil, "X-Ramier-Horodatage": horo,
                      "X-Ramier-Nonce": nonce, "X-Ramier-Contenu": contenu,
                      "X-Ramier-Signature": self.identite.signer(msg)})
        return h

    def _session(self) -> scelle.Session:
        with self._verrou_session:
            if self._ses is None or time.monotonic() - self._ses_depuis > DUREE_SESSION:
                try:
                    self._ses = scelle.Session.ouvrir(
                        lambda corps: self.requete("POST", "/v1/session", corps, scellee=False),
                        self.identite.appareil, self.identite.cle_serveur)
                except scelle.Altere as e:
                    raise ErreurReseau(str(e)) from e
                self._ses_depuis = time.monotonic()
            return self._ses

    def _oublier_session(self) -> None:
        with self._verrou_session:
            self._ses = None

    def requete(self, methode: str, chemin: str, corps: bytes = b"", delai: float | None = None,
                empreinte: bytes = b"", progres=None, brut: bool = False, scellee: bool | None = None):
        """Requête signée et scellée. empreinte : corps envoyé trame par trame,
        précédé de ces 32 octets ; progres(octets) suit ce qui passe vraiment."""
        if scellee is None:
            scellee = self.identite is not None
        repris = set()
        while True:
            try:
                return self._tenter(methode, self.prefixe + chemin, corps, delai or self.delai, empreinte, progres,
                                    brut, scellee)
            except _Coupee:
                # une connexion persistante fermée par le serveur entre deux
                # requêtes : un seul nouvel essai immédiat, sur une connexion neuve
                if "coupee" in repris:
                    raise
                repris.add("coupee")
            except ErreurServeur as e:
                if e.statut != 401 or e.motif not in ("horloge", "session") or e.motif in repris:
                    raise
                repris.add(e.motif)
                if e.motif == "session":        # serveur redémarré, ou session trop vieille
                    self._oublier_session()

    def _tenter(self, methode, uri, corps, delai, empreinte, progres, brut, scellee):
        ses = self._session() if scellee else None
        nonce = secrets.token_hex(16)
        aad = f"{methode} {uri}".encode()
        envoi, longueur = corps, len(corps)
        contenu = None
        if ses and (corps or empreinte):
            cle = scelle.deriver(ses.montant, "requete|" + nonce, 32)
            if empreinte:
                contenu, longueur = "trames", scelle.taille_scellee(len(empreinte) + len(corps))
                envoi = _suivre(scelle.trames(cle, aad, empreinte, corps), len(corps), progres)
            else:
                envoi = b"".join(scelle.trames(cle, aad, corps))
                longueur = len(envoi)
        if contenu is None:
            contenu = hashlib.sha256(envoi).hexdigest()
        h = self._entetes(methode, uri, contenu, nonce)
        if ses:
            h["X-Ramier-Session"] = ses.ident
        if longueur or methode in ("POST", "PUT"):
            h["Content-Length"] = str(longueur)
            h["Content-Type"] = "application/octet-stream" if ses else "application/json"
        c = self._connexion()
        try:
            if c.sock is not None:
                c.sock.settimeout(delai)
            else:
                c.timeout = delai
            try:
                c.request(methode, uri, body=envoi or None, headers=h)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # le serveur a pu refuser sans lire tout le corps : sa réponse dit pourquoi
                if c.sock is None:
                    raise
                c.sock.settimeout(10)
            r = c.getresponse()
            if ses and r.status < 300:
                try:
                    data = scelle.ouvrir_trames(r.read, scelle.deriver(ses.descend, "reponse|" + nonce, 32),
                                                aad + f" {r.status}".encode(), REPONSE_MAX, progres if brut else None)
                except scelle.Altere as e:
                    raise http.client.HTTPException(f"réponse altérée ({e})") from e
            else:
                data = r.read(ERREUR_MAX)
            if r.getheader("Connection", "").lower() == "close" or not r.isclosed():
                self.fermer()
        except (OSError, http.client.HTTPException) as e:
            self.fermer()
            if ses:
                self._oublier_session()
            coupee = isinstance(e, (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError,
                                    ConnectionAbortedError))
            raise (_Coupee if coupee else ErreurReseau)(str(e) or type(e).__name__) from e
        except BaseException:       # abandon en plein transfert : la connexion n'est plus utilisable
            self.fermer()
            raise
        if brut and r.status == 200:
            return data
        try:
            rep = json.loads(data) if data else {}
        except ValueError:
            rep = {}
        if r.status >= 300:
            motif = rep.get("erreur") if isinstance(rep, dict) else None
            if motif is None:
                # page d'erreur d'un relais (Cloudflare, proxy) : pas du JSON
                motif = f"http_{r.status}"
            heure = r.getheader("X-Ramier-Heure") or ""
            if motif == "horloge" and heure.isdigit():
                self.decalage = int(heure) - int(time.time())
            raise ErreurServeur(r.status, str(motif))
        return rep

    # ---------- API ----------

    def sante(self) -> dict:
        return self.requete("GET", "/v1/sante")

    def appairer(self, code: str, nom: str, cle_publique: str, dh: bytes) -> tuple[str, bytes]:
        """Rend (identifiant de ce PC, clé du serveur), la clé ayant été
        vérifiée grâce à l'empreinte que porte le code d'invitation."""
        import base64
        code, _, empreinte = code.partition(".")
        try:
            cle_serveur = base64.b64decode(self.sante()["cle"])
        except (KeyError, TypeError, ValueError):
            cle_serveur = b""
        if not secrets.compare_digest(scelle.empreinte_serveur(cle_serveur), empreinte):
            raise ErreurServeur(495, "cle_serveur")
        corps, ouvrir = scelle.sceller_appairage(cle_serveur, {
            "code": code, "nom": nom, "cle": cle_publique, "dh": scelle.b64(dh)})
        try:
            return ouvrir(self.requete("POST", "/v1/appairage", corps))["appareil"], cle_serveur
        except (scelle.Altere, KeyError) as e:
            raise ErreurReseau(str(e)) from e

    def moi(self) -> dict:
        return self.requete("GET", "/v1/moi")

    def creer(self, chemin: str, taille: int, morceau: int, modifie: int, pour: str = "", enveloppe: str = "") -> dict:
        """pour : identifiant du PC destinataire ("" : le dépôt du serveur) ;
        le serveur ne reçoit alors ni nom ni date, seulement l'enveloppe."""
        d = {"taille": taille, "taille_morceau": morceau}
        d.update({"pour": pour, "enveloppe": enveloppe} if pour else {"chemin": chemin, "modifie": modifie})
        return self.requete("POST", "/v1/envois", json.dumps(d).encode())

    def etat(self, ident: str) -> dict:
        return self.requete("GET", f"/v1/envois/{ident}")

    def morceau(self, ident: str, n: int, donnees: bytes, empreinte: str, progres=None) -> dict:
        # délai large : un gros morceau sur une ligne montante lente
        return self.requete("PUT", f"/v1/envois/{ident}/{n}", donnees, delai=900,
                            empreinte=bytes.fromhex(empreinte), progres=progres)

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

    def morceau_boite(self, ident: str, n: int, progres=None) -> bytes:
        return self.requete("GET", f"/v1/boite/{ident}/{n}", progres=progres, brut=True)

    def recu(self, ident: str) -> dict:
        return self.requete("POST", f"/v1/boite/{ident}/recu", b"{}")


def nom_du_poste() -> str:
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "poste")[:100]
