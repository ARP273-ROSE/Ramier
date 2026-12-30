"""Réception : récupère les fichiers que le serveur propose à ce PC.

C'est toujours ce PC qui va les chercher (une demande par minute) : rien n'est
ouvert vers l'extérieur. Mêmes garanties que l'envoi : morceaux en parallèle,
SHA-256 de chacun vérifié avant d'être écrit, reprise après coupure ou
fermeture, fichier rangé sous son vrai nom seulement une fois complet.

Le serveur n'est pas cru sur parole : un chemin qui sortirait du dossier de
réception est refusé ici aussi, et rien n'est jamais écrasé ni ouvert.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from .moteur import _AntiVeille
from .protocole import ErreurReseau, ErreurServeur

PERIODE = 60.0
MARGE_DISQUE = 1 << 30
EN_COURS = ".ramier-en-cours"
MORCEAU_MAX = 64 << 20

R_ATTENTE, R_RECEPTION, R_TERMINE, R_ERREUR = "attente", "reception", "recu", "erreur"

_INTERDITS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVES = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$)$", re.I)


def chemin_sur(brut) -> str | None:
    """Chemin relatif sans danger (séparateur /), ou None."""
    if not isinstance(brut, str) or not brut or len(brut) > 1024:
        return None
    parties = brut.split("/")
    if len(parties) > 32 or parties[0].lower() == EN_COURS:
        return None
    for p in parties:
        if (not p or p in (".", "..") or len(p) > 255 or _INTERDITS.search(p) or p[-1] in " ." or p[0] == " "
                or _RESERVES.match(p.split(".")[0].rstrip())):
            return None
    return brut


@dataclass
class Reception:
    ident: str
    chemin: str
    taille: int
    modifie: int
    morceau: int
    etat: str = R_ATTENTE
    confirmes: int = 0
    erreur: str = ""
    detail: str = ""
    chemin_final: str = ""
    faits: set = field(default_factory=set)

    @property
    def nb(self) -> int:
        return (self.taille + self.morceau - 1) // self.morceau

    def longueur(self, n: int) -> int:
        return min(self.morceau, self.taille - n * self.morceau)


class _Arret(Exception):
    pass


class Recepteur:
    def __init__(self, client, dossier: Path, destination: Path, paralleles: int = 4,
                 rappel=None, actif: bool = True, periode: float = PERIODE):
        self.client = client
        self.dossier = Path(dossier)            # données de l'application
        self.destination = Path(destination)    # où ranger les fichiers reçus
        self.paralleles = max(1, min(16, paralleles))
        self.rappel = rappel or (lambda *a, **k: None)
        self.periode = periode
        self.actif = actif
        self.autorise = False                   # le serveur nous propose-t-il des fichiers ?
        self.receptions: dict[str, Reception] = {}
        self.verrou = threading.RLock()
        self._reveil = threading.Event()
        self._arret = threading.Event()
        self._fil: threading.Thread | None = None
        self._veille = _AntiVeille()
        self._a_confirmer: dict[str, str] = self._lire_confirmations()

    # ---------- commandes ----------

    def demarrer(self) -> None:
        self._fil = threading.Thread(target=self._boucle, daemon=True, name="ramier-reception")
        self._fil.start()

    def arreter(self, attendre: float = 3.0) -> None:
        self._arret.set()
        self._reveil.set()
        if self._fil:
            self._fil.join(attendre)
        self._veille.liberer()

    def activer(self, oui: bool) -> None:
        self.actif = oui
        self._reveil.set()

    def verifier(self) -> None:
        """Demande tout de suite s'il y a du nouveau ; réessaie les erreurs."""
        with self.verrou:
            for r in self.receptions.values():
                if r.etat == R_ERREUR:
                    r.etat, r.erreur, r.detail = R_ATTENTE, "", ""
        self._reveil.set()

    def changer_destination(self, destination: Path) -> None:
        self.destination = Path(destination)

    def retirer_terminees(self) -> None:
        with self.verrou:
            self.receptions = {k: r for k, r in self.receptions.items() if r.etat != R_TERMINE}

    @property
    def en_cours(self) -> bool:
        with self.verrou:
            return any(r.etat == R_RECEPTION for r in self.receptions.values())

    # ---------- boucle ----------

    def _boucle(self) -> None:
        delai = 0.0
        while not self._arret.is_set():
            self._reveil.clear()
            try:
                self._cycle()
                delai = 0.0
            except _Arret:
                pass
            except ErreurReseau:
                delai = min(self.periode, max(2.0, delai * 2))
            except ErreurServeur as e:
                # accès retiré : la fenêtre l'explique déjà (moteur d'envoi) ; on redemande sans insister
                delai = min(self.periode, max(2.0, delai * 2)) if e.passagere else self.periode
            except Exception as e:  # noqa: BLE001 — la réception ne doit jamais mourir
                delai = self.periode
                self._signaler(e)
            finally:
                self._veille.liberer()
            self._reveil.wait(delai or self.periode)

    @staticmethod
    def _signaler(e: Exception) -> None:
        try:
            import traceback

            import reporting
            reporting.signaler_plantage("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        except Exception:
            pass

    def _verifier_arret(self) -> None:
        if self._arret.is_set() or not self.actif:
            raise _Arret

    def _cycle(self) -> None:
        for ident in list(self._a_confirmer):
            self._confirmer(ident)
        try:
            rep = self.client.boite()
        except ErreurServeur as e:
            if e.statut != 404:         # 404 : serveur d'avant la 1.1, sans boîte d'envoi
                raise
            rep = {}
        autorise = bool(rep.get("recoit"))
        if autorise != self.autorise:
            self.autorise = autorise
            self.rappel("reception_autorisee", None)
        morceau = int(rep.get("morceau") or 0)
        if not autorise or not 0 < morceau <= MORCEAU_MAX:
            return
        a_faire = self._mettre_a_jour(rep.get("fichiers") or [], morceau)
        if a_faire and self.actif:
            self._recuperer(a_faire)

    def _mettre_a_jour(self, fichiers: list, morceau: int) -> list[Reception]:
        with self.verrou:
            vus = set()
            for f in fichiers:
                ident, taille = str(f.get("id", "")), int(f.get("taille", -1))
                if not re.fullmatch(r"[0-9a-f]{32}", ident) or taille < 0 or ident in self._a_confirmer:
                    continue
                vus.add(ident)
                if ident not in self.receptions:
                    r = Reception(ident, str(f.get("chemin", "")), taille, int(f.get("modifie", 0)), morceau)
                    if chemin_sur(r.chemin) is None:
                        r.etat, r.erreur = R_ERREUR, "err.chemin_recu"
                    self.receptions[ident] = r
            # retirés du serveur avant d'avoir été récupérés
            for k in [k for k, r in self.receptions.items() if k not in vus and r.etat != R_TERMINE]:
                del self.receptions[k]
                self._oublier_partiel(k)
            return [r for r in self.receptions.values() if r.etat in (R_ATTENTE, R_RECEPTION)]

    # ---------- récupération ----------

    def _recuperer(self, a_faire: list[Reception]) -> None:
        self._veille.empecher()
        en_vol: dict = {}       # futur → réception
        reste: dict = {}        # ident → morceaux pas encore écrits
        panne: Exception | None = None

        def recolter(tout: bool) -> None:
            nonlocal panne
            while en_vol and (tout or len(en_vol) >= 2 * self.paralleles):
                finis, _ = wait(en_vol, return_when=FIRST_COMPLETED)
                for futur in finis:
                    r = en_vol.pop(futur)
                    e = futur.exception()
                    if e is None:
                        reste[r.ident] -= 1
                        if reste[r.ident] == 0 and r.etat == R_RECEPTION:
                            e = self._essayer(self._ranger, r)
                    if e is not None:
                        panne = self._ranger_erreur(r, e) or panne

        with ThreadPoolExecutor(self.paralleles, thread_name_prefix="ramier-r") as fils:
            for r in a_faire:
                if panne or self._arret.is_set() or not self.actif:
                    break
                e = self._essayer(self._preparer, r)
                if e is not None:
                    panne = self._ranger_erreur(r, e) or panne
                    continue
                manquants = [n for n in range(r.nb) if n not in r.faits]
                reste[r.ident] = len(manquants)
                if not manquants:
                    e = self._essayer(self._ranger, r)
                    if e is not None:
                        panne = self._ranger_erreur(r, e) or panne
                    continue
                for n in manquants:
                    recolter(False)
                    if panne or r.etat != R_RECEPTION or self._arret.is_set() or not self.actif:
                        break
                    en_vol[fils.submit(self._morceau, r, n)] = r
            recolter(True)
        with self.verrou:
            for r in a_faire:
                if r.etat == R_RECEPTION:   # interrompu : reprendra au prochain passage
                    r.etat = R_ATTENTE
        if panne:
            raise panne
        self._verifier_arret()

    @staticmethod
    def _essayer(f, *a) -> Exception | None:
        try:
            f(*a)
        except Exception as e:  # noqa: BLE001 — trié par _ranger_erreur
            return e
        return None

    def _ranger_erreur(self, r: Reception, e: Exception) -> Exception | None:
        """Erreur propre au fichier : notée sur sa ligne. Panne générale : rendue."""
        if isinstance(e, _Arret):
            return None
        if isinstance(e, ErreurReseau) or isinstance(e, ErreurServeur) and (e.passagere or e.statut in (401, 403)):
            return e
        with self.verrou:
            if r.etat != R_RECEPTION and r.etat != R_ATTENTE:
                return None
            if isinstance(e, ErreurServeur) and e.statut in (404, 410):
                # modifié ou retiré sur le serveur : la prochaine liste dira quoi faire
                self.receptions.pop(r.ident, None)
                r.etat = R_ERREUR
                self._oublier_partiel(r.ident)
                return None
            if isinstance(e, _DisquePlein):
                r.erreur = "err.pc_plein"
            elif isinstance(e, OSError):
                r.erreur = "err.ecriture"
            else:
                r.erreur = "err.serveur" if isinstance(e, ErreurServeur) else "err.interne"
                if not isinstance(e, ErreurServeur):
                    self._signaler(e)
            r.etat, r.detail = R_ERREUR, str(e)
        self.rappel("reception_erreur", r)
        return None

    def _partiel(self, ident: str, ext: str = ".part") -> Path:
        return self.destination / EN_COURS / (ident + ext)

    def _preparer(self, r: Reception) -> None:
        dossier = self.destination / EN_COURS
        dossier.mkdir(parents=True, exist_ok=True)
        part, journal = self._partiel(r.ident), self._partiel(r.ident, ".journal")
        faits: set[int] = set()
        if part.exists() and part.stat().st_size == r.taille:
            try:
                tete, *lignes = journal.read_text(encoding="ascii").split("\n")
                if tete == str(r.morceau):      # même découpage qu'avant
                    faits = {int(x) for x in lignes[:-1] if x.isdigit() and int(x) < r.nb}
            except (OSError, ValueError):
                pass
        if not faits:
            libre = shutil.disk_usage(self.destination).free
            deja = part.stat().st_size if part.exists() else 0
            if r.taille - deja + MARGE_DISQUE > libre:
                raise _DisquePlein(str(libre))
            with open(part, "wb") as f:
                f.truncate(r.taille)
            journal.write_text(f"{r.morceau}\n", encoding="ascii")
        with self.verrou:
            r.faits, r.etat = faits, R_RECEPTION
            r.confirmes = sum(r.longueur(n) for n in faits)

    def _morceau(self, r: Reception, n: int) -> None:
        self._verifier_arret()
        if r.etat != R_RECEPTION:
            raise _Arret
        for essai in range(3):
            donnees, annonce = self.client.morceau_boite(r.ident, n)
            if len(donnees) == r.longueur(n) and hashlib.sha256(donnees).hexdigest() == annonce:
                break
        else:
            raise ErreurReseau("morceau abîmé en route")
        with open(self._partiel(r.ident), "r+b") as f:
            f.seek(n * r.morceau)
            f.write(donnees)
            f.flush()
            os.fsync(f.fileno())
        with self.verrou:
            with open(self._partiel(r.ident, ".journal"), "a", encoding="ascii") as f:
                f.write(f"{n}\n")
            r.faits.add(n)
            r.confirmes += len(donnees)

    def _ranger(self, r: Reception) -> None:
        relatif = chemin_sur(r.chemin)
        if relatif is None:
            raise OSError("chemin refusé")
        racine = self.destination.resolve()
        cible = self.destination.joinpath(*relatif.split("/"))
        cible.parent.mkdir(parents=True, exist_ok=True)
        if not cible.parent.resolve().is_relative_to(racine):   # lien planté dans le dossier
            raise OSError("chemin refusé")
        part = self._partiel(r.ident)
        _marquer_internet(part)
        if r.modifie > 0:
            os.utime(part, (r.modifie, r.modifie))
        with self.verrou:
            i, final = 1, cible
            while os.path.lexists(final):
                i += 1
                final = cible.with_name(f"{cible.stem} ({i}){cible.suffix}")
            os.rename(part, final)
            self._a_confirmer[r.ident] = r.chemin
            self._ecrire_confirmations()
            r.etat, r.chemin_final, r.confirmes = R_TERMINE, str(final), r.taille
        self._oublier_partiel(r.ident)
        self._historique(r)
        self.rappel("recu", r)
        try:
            self._confirmer(r.ident)
        except (ErreurReseau, ErreurServeur):
            pass                                # retenté au prochain passage

    def _oublier_partiel(self, ident: str) -> None:
        for ext in (".part", ".journal"):
            try:
                self._partiel(ident, ext).unlink()
            except OSError:
                pass
        try:
            (self.destination / EN_COURS).rmdir()   # seulement s'il est vide
        except OSError:
            pass

    # ---------- accusés de réception ----------

    def _confirmer(self, ident: str) -> None:
        try:
            self.client.recu(ident)
        except ErreurServeur as e:
            if e.statut != 404:
                raise
        with self.verrou:
            self._a_confirmer.pop(ident, None)
            self._ecrire_confirmations()

    def _lire_confirmations(self) -> dict:
        try:
            d = json.loads((self.dossier / "recus.json").read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in d.items()}
        except (OSError, ValueError, AttributeError):
            return {}

    def _ecrire_confirmations(self) -> None:
        chemin = self.dossier / "recus.json"
        tmp = chemin.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._a_confirmer, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, chemin)
        except OSError:
            pass

    def _historique(self, r: Reception) -> None:
        try:
            with open(self.dossier / "historique.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{r.taille}\t<- {r.chemin}\t{r.chemin_final}\n")
        except OSError:
            pass


class _DisquePlein(OSError):
    pass


def _marquer_internet(chemin: Path) -> None:
    """Windows : marque le fichier « vient d'Internet », pour que Windows et
    Office gardent leurs protections à l'ouverture."""
    if sys.platform != "win32":
        return
    try:
        with open(f"{chemin}:Zone.Identifier", "w", encoding="ascii") as f:
            f.write("[ZoneTransfer]\r\nZoneId=3\r\n")
    except OSError:
        pass
