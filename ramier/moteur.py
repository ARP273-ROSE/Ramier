"""Moteur d'envoi : file de fichiers, morceaux envoyés en parallèle, reprise.

Chaque fichier est coupé en morceaux (4 à 64 Mio selon la ligne et le PC, sous
la limite de 100 Mo par requête de Cloudflare). N fils prennent les morceaux dans une file
à priorités : les fichiers se terminent dans l'ordre, mais tous les fils
travaillent toujours, même sur une suite de petits fichiers (plusieurs
fichiers sont préparés d'avance).

Robustesse :
* coupure réseau, serveur redémarré, relais saturé : on attend (2 s, 4 s…
  jusqu'à 60 s) et on reprend là où on en était, sans fin tant que
  l'application tourne ;
* application fermée, PC éteint : le journal (journal.json) garde la liste
  des fichiers ; au lancement suivant le serveur dit quels morceaux il a déjà,
  seuls les autres repartent ;
* intégrité : chaque morceau porte son SHA-256 (vérifié par le serveur avant
  d'être compté), le fichier entier une empreinte finale (vérifiée avant de
  le ranger) ; un fichier modifié pendant l'envoi est détecté et renvoyé.
"""
from __future__ import annotations

import base64
import hashlib
import heapq
import itertools
import json
import os
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import scelle
from .machine import Profil, Regulateur, fil_discret
from .protocole import Abandon, ErreurReseau, ErreurServeur

MIO = 1 << 20
MORCEAU_DEFAUT = 8 * MIO
MORCEAUX_MAX = 1 << 21

# états d'une tâche
ATTENTE, PREPARATION, ENVOI, FINALISATION, TERMINE, ERREUR, ANNULE = (
    "attente", "preparation", "envoi", "finalisation", "termine", "erreur", "annule")
DEPOSE = "depose"           # envoyé à un autre PC, qui ne l'a pas encore récupéré
ARRIVES = (TERMINE, DEPOSE)
# réglages d'affichage de Windows et macOS, sans intérêt ailleurs
FICHIERS_SYSTEME = {"desktop.ini", "thumbs.db", ".ds_store"}
ACTIFS = (PREPARATION, ENVOI, FINALISATION)

# rang des travaux d'une même tâche (plus petit = plus urgent)
_RANG = {"terminer": 0, "hacher": 1, "envoyer": 2, "preparer": 3, "annuler": 4}


@dataclass
class Tache:
    source: str                 # chemin local
    dest: str                   # chemin relatif sur le serveur (séparateur /)
    taille: int
    modifie_ns: int
    ordre: int = 0
    ident: str = field(default_factory=lambda: uuid.uuid4().hex)
    etat: str = ATTENTE
    envoi: str | None = None    # identifiant côté serveur
    morceau: int = MORCEAU_DEFAUT
    nb: int = 0
    empreintes: list = field(default_factory=list)
    restants: int = 0           # travaux de morceau pas encore faits
    confirmes: int = 0          # octets reçus par le serveur
    erreur: str = ""            # clé de message (i18n)
    detail: str = ""
    chemin_final: str = ""
    essais_complets: int = 0
    pour: str = ""              # PC destinataire ("" : le dépôt du serveur)
    pour_nom: str = ""
    colis: str = ""
    pour_cle: str = ""          # clé publique du destinataire
    cle: bytes = b""            # clé du fichier, tirée au hasard (envoi à un PC)
    enveloppe: str = ""
    en_vol: dict = field(default_factory=dict)      # morceau → octets déjà partis

    @property
    def avance(self) -> int:
        return min(self.taille, self.confirmes + sum(self.en_vol.values()))

    def longueur(self, n: int) -> int:
        return self.taille - n * self.morceau if n == self.nb - 1 else self.morceau


class Moteur:
    def __init__(self, client, dossier: Path, paralleles: int | None = None,
                 morceau: int | None = None, rappel=None):
        """paralleles, morceau : None = réglés tout seuls selon le PC et la ligne."""
        self.client = client
        self.dossier = Path(dossier)
        self.profil = Profil()
        self.regul = Regulateur(self.profil.plafond, paralleles)
        self.taille_morceau = morceau
        self.rappel = rappel or (lambda *a, **k: None)
        self.taches: list[Tache] = []
        self.verrou = threading.RLock()
        self._file: list = []
        self._seq = itertools.count()
        self._ordre = itertools.count()
        self._cond = threading.Condition(self.verrou)
        self._marche = True                 # False = en pause
        self._arret = False
        self._attente_reseau = 0.0          # moment jusqu'où on attend le réseau
        self._delai = 0.0
        self.hors_ligne = False
        self.bloque = ""                    # « identite » / « disque_plein » : arrêt jusqu'à action
        self._debits: deque = deque()       # [instant, octets] pour la vitesse
        self._debit_par_envoi = 0.0         # mesuré, retenu d'une session à l'autre
        self._premier = 0                   # tout ce qui précède est fini (listes de milliers de fichiers)
        self._fils: list[threading.Thread] = []
        self._journal_sale = False
        self._dernier_journal = 0.0
        self._veille = _AntiVeille()
        self._charger_journal()

    # ---------- démarrage / arrêt ----------

    def demarrer(self) -> None:
        for i in range(self.regul.plafond):
            f = threading.Thread(target=self._travailleur, args=(i,), name=f"ramier-{i}", daemon=True)
            f.start()
            self._fils.append(f)
        with self.verrou:
            self._alimenter()

    def arreter(self, attendre: float = 5.0) -> None:
        with self.verrou:
            self._arret = True
            self._cond.notify_all()
        fin = time.monotonic() + attendre
        for f in self._fils:
            f.join(max(0.0, fin - time.monotonic()))
        self._ecrire_journal(force=True)
        self._veille.liberer()

    def pause(self, oui: bool) -> None:
        with self.verrou:
            self._marche = not oui
            if self._marche:
                self._alimenter()
            self._cond.notify_all()
        self._maj_veille()

    @property
    def en_pause(self) -> bool:
        return not self._marche

    def debloquer(self) -> None:
        """Après une nouvelle identité ou de la place libérée."""
        with self.verrou:
            self.bloque = ""
            self._attente_reseau = 0.0
            for t in self.taches:
                if t.etat == ERREUR and t.erreur in ("err.disque_plein", "err.identite"):
                    t.etat, t.erreur = ATTENTE, ""
            self._premier = 0
            self._alimenter()
            self._cond.notify_all()

    # ---------- ajout de fichiers ----------

    def ajouter(self, chemins, pour: str = "", pour_nom: str = "", pour_cle: str = "") -> tuple[int, int]:
        """Ajoute fichiers et dossiers (dossier : son nom + son arborescence).
        Rend (nombre de fichiers ajoutés, octets)."""
        nouvelles = []
        for c in chemins:
            p = Path(c)
            if p.is_dir():
                base = p.parent
                for racine, dossiers, fichiers in os.walk(p, followlinks=False):
                    dossiers.sort()
                    for nom in sorted(fichiers):
                        if nom.lower() in FICHIERS_SYSTEME:
                            continue
                        f = Path(racine) / nom
                        t = self._tache_pour(f, f.relative_to(base).as_posix())
                        if t:
                            nouvelles.append(t)
            elif p.is_file():
                t = self._tache_pour(p, p.name)
                if t:
                    nouvelles.append(t)
        with self.verrou:
            en_cours = {(t.source, t.taille, t.modifie_ns, t.pour) for t in self.taches
                        if t.etat not in (TERMINE, ANNULE)}
            ajout = [t for t in nouvelles if (t.source, t.taille, t.modifie_ns, pour) not in en_cours]
            for t in ajout:
                t.pour, t.pour_nom, t.pour_cle = pour, pour_nom, pour_cle
                t.ordre = next(self._ordre)
                self.taches.append(t)
            self._journal_sale = True
            self._alimenter()
            self._cond.notify_all()
        self._ecrire_journal()
        self._maj_veille()
        return len(ajout), sum(t.taille for t in ajout)

    def _tache_pour(self, f: Path, dest: str):
        try:
            if f.is_symlink() and f.is_dir():
                return None
            st = f.stat()
        except OSError:
            return None
        return Tache(source=str(f), dest=dest, taille=st.st_size, modifie_ns=st.st_mtime_ns,
                     morceau=self.taille_morceau or MORCEAU_DEFAUT)

    # ---------- actions sur une tâche ----------

    def annuler(self, ident: str) -> None:
        with self.verrou:
            t = self._trouver(ident)
            if t is None or t.etat in (TERMINE, ANNULE):
                return
            envoi = "colis:" + t.colis if t.etat == DEPOSE else t.envoi
            t.etat = ANNULE
            t.envoi = None
            self._journal_sale = True
            if envoi:
                self._pousser(t, "annuler", 0, envoi)
            self._alimenter()
        self._ecrire_journal()
        self._maj_veille()

    def relancer(self, ident: str) -> None:
        with self.verrou:
            t = self._trouver(ident)
            if t is None or t.etat != ERREUR:
                return
            t.etat, t.erreur, t.detail = ATTENTE, "", ""
            self._premier = 0
            self._alimenter()
            self._cond.notify_all()
        self._maj_veille()

    def retirer_terminees(self) -> None:
        with self.verrou:
            self.taches = [t for t in self.taches if t.etat not in (TERMINE, ANNULE)]
            self._premier = 0
            self._journal_sale = True
        self._ecrire_journal()

    def _trouver(self, ident: str):
        for t in self.taches:
            if t.ident == ident:
                return t
        return None

    # ---------- état pour l'interface ----------

    def vitesse(self) -> float:
        """Octets par seconde partis sur les 8 dernières secondes."""
        with self.verrou:
            maintenant = time.monotonic()
            while self._debits and maintenant - self._debits[0][0] > 8:
                self._debits.popleft()
            if not self._debits:
                return 0.0
            duree = max(2.0, maintenant - self._debits[0][0])
            return sum(o for _, o in self._debits) / duree

    def bilan(self) -> dict:
        with self.verrou:
            vivantes = [t for t in self.taches if t.etat not in (ANNULE,)]
            total = sum(t.taille for t in vivantes)
            fait = sum(t.taille if t.etat in ARRIVES else t.avance for t in vivantes)
            return {"total": total, "fait": fait,
                    "fichiers": len(vivantes), "termines": sum(t.etat in ARRIVES for t in vivantes),
                    "erreurs": sum(t.etat == ERREUR for t in vivantes),
                    "actif": any(t.etat in ACTIFS or t.etat == ATTENTE for t in vivantes),
                    "hors_ligne": self.hors_ligne, "attente": max(0.0, self._attente_reseau - time.monotonic()),
                    "bloque": self.bloque, "pause": not self._marche}

    # ---------- file de travaux ----------

    def _pousser(self, t: Tache, nature: str, n: int = 0, extra=None) -> None:
        heapq.heappush(self._file, ((t.ordre, _RANG[nature], n), next(self._seq), (nature, t, n, extra)))
        self._cond.notify()

    def _morceaux_en_file(self) -> int:
        return sum(1 for _, _, j in self._file if j[0] in ("envoyer", "hacher"))

    def _en_activite(self) -> bool:
        with self.verrou:
            return any(t.etat in ACTIFS or t.etat == ATTENTE for t in self.taches[self._premier:])

    def _alimenter(self) -> None:
        """Prépare d'avance assez de fichiers pour occuper tous les fils."""
        if self.bloque or not self._marche:
            return
        finis = (*ARRIVES, ANNULE, ERREUR)
        while self._premier < len(self.taches) and self.taches[self._premier].etat in finis:
            self._premier += 1
        plafond = self.regul.plafond
        if len(self._file) >= 2 * plafond and self._morceaux_en_file() >= 2 * plafond:
            return
        actives = 0
        for i in range(self._premier, len(self.taches)):
            t = self.taches[i]
            if actives >= 4 * plafond:
                break
            if t.etat in ACTIFS:
                actives += 1
            elif t.etat == ATTENTE:
                t.etat = PREPARATION
                actives += 1
                self._pousser(t, "preparer")

    def _travailleur(self, rang: int = 0) -> None:
        fil_discret()
        while True:
            with self.verrou:
                while not self._arret and (not self._file or not self._marche or self.bloque
                                           or rang >= self.regul.voulu or time.monotonic() < self._attente_reseau):
                    attente = self._attente_reseau - time.monotonic()
                    self._cond.wait(timeout=min(1.0, attente) if attente > 0 else 1.0)
                if self._arret:
                    return
                _, _, travail = heapq.heappop(self._file)
            nature, t, n, extra = travail
            if t.etat == ANNULE and nature != "annuler":
                continue
            try:
                getattr(self, "_" + nature)(t, n, extra)
                self._succes_reseau()
            except Abandon:
                pass
            except ErreurReseau as e:
                self._echec_reseau(travail, str(e))
            except ErreurServeur as e:
                self._erreur_serveur(travail, e)
            except OSError as e:
                self._echec_tache(t, "err.lecture", str(e))
            except Exception as e:  # noqa: BLE001 — un fil ne doit jamais mourir
                self._echec_tache(t, "err.interne", f"{type(e).__name__}: {e}")
                try:
                    import reporting
                    import traceback
                    reporting.signaler_plantage(traceback.format_exc())
                except Exception:
                    pass
            if nature == "envoyer":
                with self.verrou:
                    t.en_vol.pop(n, None)
            self._ecrire_journal()

    # ---------- travaux ----------

    def _preparer(self, t: Tache, n, extra) -> None:
        st = os.stat(t.source)
        if st.st_size != t.taille or st.st_mtime_ns != t.modifie_ns:
            # modifié depuis l'ajout : on repart sur la version actuelle
            with self.verrou:
                t.taille, t.modifie_ns, t.envoi, t.cle = st.st_size, st.st_mtime_ns, None, b""
        if t.envoi is None and not t.cle:
            t.morceau = self.taille_morceau or self.profil.morceau(
                t.taille, self._debit_par_envoi, t.taille // MORCEAUX_MAX)
        modifie = t.modifie_ns // 1_000_000_000
        if t.pour:
            if not self._preparer_enveloppe(t, modifie):
                return
            nb = (t.taille + t.morceau - 1) // t.morceau
            rep = self.client.creer(t.dest, t.taille + nb * scelle.SURCOUT_COLIS, t.morceau + scelle.SURCOUT_COLIS,
                                    modifie, t.pour, t.enveloppe)
            rep["taille_morceau"] -= scelle.SURCOUT_COLIS
        else:
            rep = self.client.creer(t.dest, t.taille, t.morceau, modifie)
        recus = _bits(rep["recus"], rep["nb_morceaux"])
        with self.verrou:
            if t.etat == ANNULE:
                self._pousser(t, "annuler", 0, rep["id"])
                return
            if t.envoi and t.envoi != rep["id"]:
                t.empreintes = []
            t.envoi, t.nb, t.morceau = rep["id"], rep["nb_morceaux"], rep["taille_morceau"]
            if len(t.empreintes) != t.nb:
                t.empreintes = [None] * t.nb
            t.etat, t.confirmes, t.restants = ENVOI, 0, 0
            for i in range(t.nb):
                if recus[i]:
                    t.confirmes += t.longueur(i)
                    if t.empreintes[i] is None:
                        t.restants += 1
                        self._pousser(t, "hacher", i)
                else:
                    t.empreintes[i] = None
                    t.restants += 1
                    self._pousser(t, "envoyer", i)
            if t.restants == 0:
                self._pousser(t, "terminer")
            self._journal_sale = True
            self._alimenter()

    def _preparer_enveloppe(self, t: Tache, modifie: int) -> bool:
        """Clé du fichier et enveloppe pour le destinataire, faites une seule fois
        (gardées au journal : c'est ce qui permet de reprendre l'envoi)."""
        from .reception import chemin_sur, est_piege
        if chemin_sur(t.dest) is None or est_piege(t.dest):    # le serveur, lui, ne voit pas le nom
            self._echec_tache(t, "err.chemin_recu" if chemin_sur(t.dest) is None else "err.raccourci", t.dest)
            return False
        if not t.cle:
            cle = scelle.nouvelle_cle_fichier()
            try:
                enveloppe = scelle.fermer_enveloppe(base64.b64decode(t.pour_cle), {
                    "chemin": t.dest, "taille": t.taille, "morceau": t.morceau, "modifie": modifie,
                    "cle": scelle.b64(cle)})
            except (scelle.Altere, ValueError):
                self._echec_tache(t, "err.destinataire", "clé")
                return False
            with self.verrou:
                t.cle, t.enveloppe = cle, enveloppe
                self._journal_sale = True
        return True

    def _lire(self, t: Tache, n: int) -> bytes:
        longueur = t.longueur(n)
        with open(t.source, "rb", buffering=0) as f:
            f.seek(n * t.morceau)
            morceaux, reste = [], longueur
            while reste:
                b = f.read(reste)
                if not b:
                    raise OSError("fichier raccourci pendant l'envoi")
                morceaux.append(b)
                reste -= len(b)
        return morceaux[0] if len(morceaux) == 1 else b"".join(morceaux)

    def _a_envoyer(self, t: Tache, n: int) -> tuple[bytes, str]:
        """(octets à envoyer, leur SHA-256) : chiffrés s'ils vont à un autre PC."""
        donnees = self._lire(t, n)
        h = hashlib.sha256(donnees)
        if t.pour:
            donnees = scelle.chiffrer_morceau(t.cle, n, t.taille, t.morceau, donnees, h.digest())
            h = hashlib.sha256(donnees)
        return donnees, h.hexdigest()

    def _suivre(self, t: Tache, n: int):
        """Fonction appelée au fil des octets partis ; arrête le transfert si
        l'envoi est annulé ou Ramier fermé."""
        longueur = t.longueur(n)

        def progres(fait: int) -> None:
            fait = min(fait, longueur)
            with self.verrou:
                if self._arret or t.etat == ANNULE:
                    raise Abandon
                nouveaux = fait - t.en_vol.get(n, 0)
                t.en_vol[n] = fait
                if nouveaux <= 0:           # le morceau est reparti du début
                    return
                maintenant = time.monotonic()
                if self._debits and maintenant - self._debits[-1][0] < 0.2:
                    self._debits[-1][1] += nouveaux
                else:
                    self._debits.append([maintenant, nouveaux])
                avant = self.regul.voulu
                self.regul.noter(nouveaux, maintenant)
                if self.regul.voulu != avant:
                    self._debit_par_envoi = self.regul.debit / max(1, avant)
                    self._cond.notify_all()
        return progres

    def _hacher(self, t: Tache, n: int, extra) -> None:
        self._morceau_fait(t, n, self._a_envoyer(t, n)[1], compte=False)

    def _envoyer(self, t: Tache, n: int, extra) -> None:
        donnees, h = self._a_envoyer(t, n)
        if t.etat == ANNULE or t.envoi is None:
            return
        self.client.morceau(t.envoi, n, donnees, h, self._suivre(t, n))
        self._morceau_fait(t, n, h, compte=True)

    def _morceau_fait(self, t: Tache, n: int, h: str, compte: bool) -> None:
        with self.verrou:
            t.en_vol.pop(n, None)
            if t.etat != ENVOI or t.empreintes[n] is not None:
                return
            t.empreintes[n] = h
            if compte:
                t.confirmes += t.longueur(n)
            t.restants -= 1
            if t.restants == 0:
                self._pousser(t, "terminer")
            self._alimenter()

    def _terminer(self, t: Tache, n, extra) -> None:
        st = os.stat(t.source)
        if st.st_size != t.taille or st.st_mtime_ns != t.modifie_ns:
            self._recommencer(t, "fichier modifié pendant l'envoi")
            return
        h = hashlib.sha256()
        for x in t.empreintes:
            h.update(bytes.fromhex(x))
        with self.verrou:
            t.etat = FINALISATION
        try:
            rep = self.client.terminer(t.envoi, h.hexdigest())
        except ErreurServeur as e:
            if e.statut == 422 and e.motif == "empreinte_finale":
                self._recommencer(t, "empreinte finale différente")
                return
            if e.statut == 409 and e.motif == "morceaux_manquants":
                with self.verrou:
                    t.etat = PREPARATION
                    self._pousser(t, "preparer")
                return
            raise
        with self.verrou:
            t.etat, t.chemin_final, t.envoi = TERMINE, rep.get("chemin", t.dest), None
            if t.pour:
                t.etat, t.colis = DEPOSE, rep.get("colis", "")
            t.empreintes = []
            self._journal_sale = True
            self._alimenter()
        self._historique(t)
        self.rappel("termine", t)
        self._maj_veille()

    def _annuler(self, t: Tache, n, envoi) -> None:
        try:
            if envoi.startswith("colis:"):
                self.client.annuler_colis(envoi[6:])
            else:
                self.client.annuler(envoi)
        except ErreurServeur as e:
            if e.statut != 404:
                raise

    def suivre_colis(self) -> None:
        """Demande au serveur quels fichiers ont été récupérés par leur destinataire."""
        with self.verrou:
            if not any(t.etat == DEPOSE for t in self.taches):
                return
        recus = {c["id"]: c.get("recu") for c in self.client.colis()}
        arrives = []
        with self.verrou:
            for t in self.taches:
                # absent de la liste : trace effacée après 30 jours, il a été récupéré
                if t.etat == DEPOSE and recus.get(t.colis, 1):
                    t.etat = TERMINE
                    arrives.append(t)
            self._journal_sale = self._journal_sale or bool(arrives)
        self._ecrire_journal(force=bool(arrives))
        for t in arrives:
            self.rappel("recupere", t)

    def _recommencer(self, t: Tache, pourquoi: str) -> None:
        """Repart de zéro (fichier modifié, empreinte finale fausse) — 2 fois au plus."""
        envoi = t.envoi
        with self.verrou:
            t.essais_complets += 1
            if t.essais_complets > 2:
                self._echec_tache(t, "err.integrite", pourquoi)
                return
            try:
                st = os.stat(t.source)
                t.taille, t.modifie_ns = st.st_size, st.st_mtime_ns
            except OSError:
                pass
            t.envoi, t.empreintes, t.confirmes, t.cle = None, [], 0, b""
            t.etat = PREPARATION
        # l'ancien envoi est effacé AVANT de préparer le nouveau, sinon le
        # serveur pourrait le proposer en reprise avec des morceaux périmés
        if envoi:
            try:
                self._annuler(t, 0, envoi)
            except (ErreurReseau, ErreurServeur):
                with self.verrou:
                    self._pousser(t, "annuler", 0, envoi)
        with self.verrou:
            self._pousser(t, "preparer")

    # ---------- erreurs ----------

    def _succes_reseau(self) -> None:
        if self._delai or self.hors_ligne:
            with self.verrou:
                self._delai = 0.0
                if self.hors_ligne:
                    self.hors_ligne = False
                    self.rappel("en_ligne", None)

    def _echec_reseau(self, travail, detail: str) -> None:
        nature, t, n, extra = travail
        with self.verrou:
            self._delai = min(60.0, max(2.0, self._delai * 2))
            self._attente_reseau = time.monotonic() + self._delai
            premier = not self.hors_ligne
            self.regul.coupure()
            self.hors_ligne = True
            self._remettre(travail)
        if premier:
            self.rappel("hors_ligne", None, detail=detail)

    def _remettre(self, travail) -> None:
        nature, t, n, extra = travail
        if t.etat == ANNULE and nature != "annuler":
            return
        if nature == "terminer" and t.etat == FINALISATION:
            t.etat = ENVOI
        self._pousser(t, nature, n, extra)

    def _erreur_serveur(self, travail, e: ErreurServeur) -> None:
        nature, t, n, extra = travail
        if e.passagere:
            self._echec_reseau(travail, str(e))
            return
        if e.statut == 422 and e.motif == "morceau_different" and t.etat == ENVOI:
            self._recommencer(t, "contenu différent")
            return
        if e.statut == 403 and e.motif == "destinataire":
            self._echec_tache(t, "err.destinataire", str(e))
            return
        if e.statut == 401 or (e.statut == 403 and e.motif != "invitation_invalide"):
            with self.verrou:
                self.bloque = "identite"
                self._remettre(travail)
            self.rappel("identite", None, detail=e.motif)
            return
        if e.statut == 507:
            with self.verrou:
                self.bloque = "disque_plein"
                self._remettre(travail)
            self.rappel("disque_plein", None)
            return
        if e.statut in (404, 410) and nature != "annuler":
            # envoi effacé côté serveur (ménage, annulation ailleurs) : on le recrée
            with self.verrou:
                if t.etat not in (ANNULE, *ARRIVES, ERREUR, PREPARATION):
                    t.envoi, t.empreintes, t.confirmes = None, [], 0
                    t.etat = PREPARATION
                    self._pousser(t, "preparer")
            return
        if nature == "annuler":
            return
        cle = {"chemin": "err.chemin", "taille": "err.taille", "trop_de_morceaux": "err.taille",
               "raccourci": "err.raccourci"}.get(e.motif, "err.serveur")
        self._echec_tache(t, cle, str(e))

    def _echec_tache(self, t: Tache, cle: str, detail: str) -> None:
        with self.verrou:
            if t.etat in (ANNULE, *ARRIVES):
                return
            t.etat, t.erreur, t.detail = ERREUR, cle, detail
            # ses travaux restants deviennent sans objet
            self._file = [x for x in self._file if x[2][1] is not t or x[2][0] == "annuler"]
            heapq.heapify(self._file)
            self._journal_sale = True
            self._alimenter()
        self.rappel("erreur", t)
        self._maj_veille()

    # ---------- journal (reprise après fermeture) ----------

    def _chemin_journal(self) -> Path:
        return self.dossier / "journal.json"

    def _ecrire_journal(self, force: bool = False) -> None:
        with self.verrou:
            if not self._journal_sale and not force:
                return
            if not force and time.monotonic() - self._dernier_journal < max(2.0, len(self.taches) / 1000):
                return
            self._journal_sale = False
            self._dernier_journal = time.monotonic()
            d = [{"source": t.source, "dest": t.dest, "taille": t.taille, "modifie_ns": t.modifie_ns,
                  "envoi": t.envoi, "morceau": t.morceau, "etat": t.etat if t.etat in (ERREUR, DEPOSE) else ATTENTE,
                  "erreur": t.erreur, "detail": t.detail, "pour": t.pour, "pour_nom": t.pour_nom,
                  "colis": t.colis, "pour_cle": t.pour_cle, "cle": scelle.b64(t.cle), "enveloppe": t.enveloppe}
                 for t in self.taches if t.etat not in (TERMINE, ANNULE)]
        tmp = self._chemin_journal().with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "debit": self._debit_par_envoi, "taches": d}, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._chemin_journal())
        except OSError:
            pass

    def _charger_journal(self) -> None:
        try:
            d = json.loads(self._chemin_journal().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        try:
            self._debit_par_envoi = float(d.get("debit") or 0)
        except (TypeError, ValueError):
            pass
        for x in d.get("taches", []):
            try:
                t = Tache(source=x["source"], dest=x["dest"], taille=int(x["taille"]),
                          modifie_ns=int(x["modifie_ns"]), morceau=int(x.get("morceau") or MORCEAU_DEFAUT))
            except (KeyError, TypeError, ValueError):
                continue
            t.envoi = x.get("envoi")
            t.pour, t.pour_nom, t.colis = x.get("pour", ""), x.get("pour_nom", ""), x.get("colis", "")
            t.pour_cle, t.enveloppe = x.get("pour_cle", ""), x.get("enveloppe", "")
            t.cle = base64.b64decode(x.get("cle") or "")
            t.ordre = next(self._ordre)
            if x.get("etat") == DEPOSE and t.colis:
                t.etat = DEPOSE
            if x.get("etat") == ERREUR:
                t.etat, t.erreur, t.detail = ERREUR, x.get("erreur", ""), x.get("detail", "")
            self.taches.append(t)

    def _historique(self, t: Tache) -> None:
        try:
            with open(self.dossier / "historique.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{t.taille}\t{t.source}\t{t.pour_nom + ": " if t.pour else ""}{t.chemin_final}\n")
        except OSError:
            pass

    def _maj_veille(self) -> None:
        if self._marche and not self.bloque and self._en_activite():
            self._veille.empecher()
        else:
            self._veille.liberer()


def _bits(b64: str, nb: int) -> list[bool]:
    brut = base64.b64decode(b64) if b64 else b""
    return [bool(brut[i // 8] >> (i % 8) & 1) if i // 8 < len(brut) else False for i in range(nb)]


class _AntiVeille:
    """Windows : empêche la mise en veille automatique pendant un envoi
    (l'écran peut s'éteindre). Rien ailleurs."""

    def __init__(self):
        self.actif = False
        self._fil = None
        self._stop = threading.Event()

    def empecher(self) -> None:
        if self.actif or sys.platform != "win32":
            return
        self.actif = True
        self._stop.clear()
        # SetThreadExecutionState vaut pour le fil appelant : un fil dédié le garde
        self._fil = threading.Thread(target=self._garder, daemon=True, name="ramier-veille")
        self._fil.start()

    def _garder(self) -> None:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        self._stop.wait()
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)

    def liberer(self) -> None:
        if self.actif:
            self.actif = False
            self._stop.set()
