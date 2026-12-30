"""Textes de Ramier en français et en anglais, langue détectée automatiquement.

Règles (les mêmes que MountMonitor) :
* chaque clé existe dans les deux langues — un test l'exige ;
* les champs de format ({n}, {nom}…) sont les mêmes d'une langue à l'autre,
  sinon le texte lèverait une erreur à l'exécution, chez l'utilisateur ;
* une clé manquante retombe sur l'anglais, puis sur la clé elle-même :
  un texte non traduit est un défaut cosmétique, un bouton vide est une panne.

Ce module ne dépend pas de Qt : le moteur l'utilise aussi.
"""
from __future__ import annotations

import os
import sys

LANGUES = ("fr", "en")
_langue = None


def detecter() -> str:
    """Langue d'AFFICHAGE du système (pas celle des formats de date).

    Windows : GetUserDefaultUILanguage (la locale de format peut être
    britannique chez un francophone, et inversement). macOS : la liste
    AppleLanguages des préférences globales, lue sans lancer de commande.
    Linux : variables d'environnement.
    """
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var, "")
        if val and val not in ("C", "POSIX") and not val.startswith("C."):
            return "fr" if val.lower().startswith("fr") else "en"
    if sys.platform == "win32":
        try:
            import ctypes
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "fr" if (langid & 0x3FF) == 0x0C else "en"
        except Exception:
            pass
    if sys.platform == "darwin":
        try:
            import plistlib
            from pathlib import Path
            chemin = Path.home() / "Library" / "Preferences" / ".GlobalPreferences.plist"
            with open(chemin, "rb") as f:
                langues = plistlib.load(f).get("AppleLanguages") or []
            if langues:
                return "fr" if str(langues[0]).lower().startswith("fr") else "en"
        except Exception:
            pass
    return "en"


def definir_langue(code: str | None) -> str:
    """Fixe la langue ('fr', 'en', ou None/'auto' pour la détection)."""
    global _langue
    _langue = code if code in LANGUES else detecter()
    return _langue


def langue() -> str:
    return _langue or definir_langue(None)


def tr(cle: str, **champs) -> str:
    textes = TEXTES.get(cle)
    if not textes:
        return cle
    modele = textes.get(langue()) or textes.get("en") or cle
    try:
        return modele.format(**champs) if champs else modele
    except (KeyError, IndexError, ValueError):
        return modele


def pluriel(n: int, cle_un: str, cle_plusieurs: str, **champs) -> str:
    return tr(cle_un if n == 1 else cle_plusieurs, n=n, **champs)


def octets(n: float) -> str:
    """Taille lisible : « 1,4 Go » / « 1.4 GB » (puissances de 1000, comme l'Explorateur… de nos jours)."""
    unites = ("o", "ko", "Mo", "Go", "To", "Po") if langue() == "fr" else ("B", "kB", "MB", "GB", "TB", "PB")
    n = float(n)
    i = 0
    while n >= 1000 and i < len(unites) - 1:
        n /= 1000
        i += 1
    texte = f"{n:.0f}" if i == 0 or n >= 100 else f"{n:.1f}"
    if langue() == "fr":
        texte = texte.replace(".", ",")
    return f"{texte} {unites[i]}"


def duree(secondes: float) -> str:
    s = int(max(0, secondes))
    if s < 60:
        return tr("duree.s", s=s)
    if s < 3600:
        return tr("duree.min", m=s // 60, s=s % 60)
    if s < 86400:
        return tr("duree.h", h=s // 3600, m=(s % 3600) // 60)
    return tr("duree.j", j=s // 86400, h=(s % 86400) // 3600)


TEXTES: dict[str, dict[str, str]] = {
    # ---- fenêtre
    "app.sous_titre": {"fr": "Envoyer et recevoir des fichiers de toute taille, en toute sécurité.",
                       "en": "Send and receive files of any size, securely."},
    "zone.deposer": {"fr": "Glissez ici des fichiers ou des dossiers", "en": "Drop files or folders here"},
    "zone.ou": {"fr": "ou", "en": "or"},
    "bouton.fichiers": {"fr": "Ajouter des fichiers…", "en": "Add files…"},
    "bouton.dossier": {"fr": "Ajouter un dossier…", "en": "Add a folder…"},
    "bouton.pause": {"fr": "Mettre en pause", "en": "Pause"},
    "bouton.reprendre": {"fr": "Reprendre", "en": "Resume"},
    "bouton.nettoyer": {"fr": "Retirer les lignes terminées", "en": "Clear finished lines"},
    "col.fichier": {"fr": "Fichier", "en": "File"},
    "col.taille": {"fr": "Taille", "en": "Size"},
    "col.progression": {"fr": "Progression", "en": "Progress"},
    "col.etat": {"fr": "État", "en": "Status"},
    "etat.attente": {"fr": "En attente", "en": "Waiting"},
    "etat.preparation": {"fr": "Préparation", "en": "Preparing"},
    "etat.envoi": {"fr": "Envoi", "en": "Sending"},
    "etat.finalisation": {"fr": "Vérification", "en": "Checking"},
    "etat.termine": {"fr": "Envoyé ✓", "en": "Sent ✓"},
    "etat.erreur": {"fr": "Erreur", "en": "Error"},
    "etat.annule": {"fr": "Annulé", "en": "Cancelled"},
    # ---- envoi vers un autre PC
    "dest.titre": {"fr": "À qui envoyer ?", "en": "Who is it for?"},
    "dest.question": {"fr": "Envoyer « {nom} » à :", "en": "Send “{nom}” to:"},
    "dest.question_plusieurs": {"fr": "Envoyer « {nom} » et {n} autre(s) à :", "en": "Send “{nom}” and {n} more to:"},
    "dest.serveur": {"fr": "Le serveur ({serveur})", "en": "The server ({serveur})"},
    "etat.depose": {"fr": "Attend d'être récupéré", "en": "Waiting to be collected"},
    "etat.recupere": {"fr": "Récupéré ✓", "en": "Collected ✓"},
    "dest.recupere": {"fr": "{nom} a récupéré : {fichier}", "en": "{nom} collected: {fichier}"},
    "err.destinataire": {"fr": "Ce destinataire n'est plus disponible", "en": "This recipient is no longer available"},
    # ---- réception
    "onglet.envois": {"fr": "Envois", "en": "Sent"},
    "onglet.recus": {"fr": "Reçus", "en": "Received"},
    "etat.reception": {"fr": "Réception", "en": "Receiving"},
    "etat.recu": {"fr": "Reçu ✓", "en": "Received ✓"},
    "recep.dossier": {"fr": "Rangés dans : {dossier}", "en": "Saved in: {dossier}"},
    "recep.nom_dossier": {"fr": "Reçus de Ramier", "en": "Received by Ramier"},
    "recep.ouvrir": {"fr": "Ouvrir le dossier", "en": "Open folder"},
    "recep.verifier": {"fr": "Vérifier maintenant", "en": "Check now"},
    "recep.arrive": {"fr": "Fichier reçu : {nom}", "en": "File received: {nom}"},
    "recep.arrives": {"fr": "{n} fichiers reçus", "en": "{n} files received"},
    "recep.suspendue": {"fr": "Réception automatique désactivée (menu Réglages).",
                        "en": "Automatic receiving is off (Settings menu)."},
    "menu.recevoir": {"fr": "Recevoir automatiquement", "en": "Receive automatically"},
    "menu.dossier_reception": {"fr": "Dossier des fichiers reçus…", "en": "Folder for received files…"},
    "menu.dossier_occupe": {"fr": "Une réception est en cours : changez de dossier quand elle sera finie.",
                            "en": "Files are being received: change the folder once this is finished."},
    "menu.arriere_plan": {"fr": "Démarrer avec Windows et rester près de l'horloge",
                          "en": "Start with Windows and stay near the clock"},
    "menu.arriere_plan.ok": {"fr": "Ramier démarrera avec Windows. Fermer la fenêtre le laissera actif près de "
                                   "l'horloge ; pour l'arrêter : clic droit sur son icône → Quitter.",
                             "en": "Ramier will start with Windows. Closing the window keeps it running near "
                                   "the clock; to stop it: right-click its icon → Quit."},
    "menu.arriere_plan.echec": {"fr": "Windows a refusé ce réglage.", "en": "Windows refused this setting."},
    "tray.ouvrir": {"fr": "Ouvrir Ramier", "en": "Open Ramier"},
    "err.chemin_recu": {"fr": "Nom de fichier refusé", "en": "File name refused"},
    "err.pc_plein": {"fr": "Plus assez de place sur ce PC", "en": "Not enough space on this PC"},
    "err.ecriture": {"fr": "Écriture impossible dans le dossier de réception",
                     "en": "Cannot write to the receiving folder"},
    "menu.annuler": {"fr": "Annuler l'envoi", "en": "Cancel sending"},
    "menu.relancer": {"fr": "Réessayer", "en": "Retry"},
    "menu.montrer": {"fr": "Afficher dans le dossier", "en": "Show in folder"},
    "bilan.vide": {"fr": "Aucun envoi en cours.", "en": "Nothing being sent."},
    "bilan.progres": {"fr": "{fait} sur {total} — {vitesse}/s — reste environ {reste}",
                      "en": "{fait} of {total} — {vitesse}/s — about {reste} left"},
    "bilan.progres_sans_vitesse": {"fr": "{fait} sur {total}", "en": "{fait} of {total}"},
    "bilan.fichiers": {"fr": "{termines} fichier(s) envoyé(s) sur {fichiers}", "en": "{termines} of {fichiers} file(s) sent"},
    "bilan.erreurs": {"fr": "{erreurs} en erreur", "en": "{erreurs} with an error"},
    "bilan.fini": {"fr": "Tout est envoyé ✓", "en": "Everything has been sent ✓"},
    "bilan.pause": {"fr": "En pause.", "en": "Paused."},
    "etat.connecte": {"fr": "Connecté à {serveur} — {libre} libres", "en": "Connected to {serveur} — {libre} free"},
    "etat.connexion": {"fr": "Connexion à {serveur}…", "en": "Connecting to {serveur}…"},
    "etat.hors_ligne": {"fr": "Connexion perdue — nouvel essai dans {s} s. Les envois reprendront tout seuls.",
                        "en": "Connection lost — retrying in {s} s. Sending will resume by itself."},
    "etat.injoignable": {"fr": "Serveur injoignable pour l'instant ({detail}). Les fichiers attendront.",
                         "en": "Server unreachable for now ({detail}). Files will wait."},
    "ajout.analyse": {"fr": "Lecture de la liste des fichiers…", "en": "Reading the list of files…"},
    "dest.code": {"fr": "Chiffré pour ce PC seul. Code de sécurité : {code}",
                  "en": "Encrypted for this PC only. Security code: {code}"},
    "dest.cle_changee": {"fr": "La clé de « {nom} » a changé : envoi bloqué par sécurité. Prévenez le propriétaire du serveur.",
                         "en": "The key of “{nom}” has changed: sending blocked for safety. Tell the server owner."},
    "a_propos.code": {"fr": "<br><br>Code de sécurité de ce PC : <b>{code}</b>",
                      "en": "<br><br>Security code of this PC: <b>{code}</b>"},
    "invit.serveur_faux": {"fr": "Le serveur ne correspond pas à cette invitation : connexion refusée par sécurité.",
                           "en": "The server does not match this invitation: connection refused for safety."},
    "err.enveloppe": {"fr": "Contenu illisible ou modifié : refusé", "en": "Unreadable or altered content: refused"},
    "ajout.fait": {"fr": "{n} fichier(s) ajouté(s) — {taille}", "en": "{n} file(s) added — {taille}"},
    "ajout.rien": {"fr": "Rien de nouveau à envoyer (déjà dans la liste ?).",
                   "en": "Nothing new to send (already in the list?)."},
    # ---- erreurs d'un fichier
    "err.lecture": {"fr": "Fichier illisible (déplacé, supprimé ou ouvert par un autre programme)",
                    "en": "File unreadable (moved, deleted or open in another program)"},
    "err.chemin": {"fr": "Nom de fichier refusé par le serveur", "en": "File name refused by the server"},
    "err.raccourci": {"fr": "Raccourci Windows : refusé par sécurité", "en": "Windows shortcut: refused for safety"},
    "err.taille": {"fr": "Fichier trop grand pour le serveur", "en": "File too large for the server"},
    "err.serveur": {"fr": "Refusé par le serveur", "en": "Refused by the server"},
    "err.integrite": {"fr": "Le fichier change sans arrêt pendant l'envoi", "en": "The file keeps changing while being sent"},
    "err.interne": {"fr": "Erreur interne (un rapport a été préparé)", "en": "Internal error (a report was prepared)"},
    "err.disque_plein": {"fr": "Serveur plein", "en": "Server full"},
    "err.identite": {"fr": "Accès refusé", "en": "Access refused"},
    # ---- blocages
    "bloque.identite": {"fr": "Le serveur ne reconnaît plus ce PC (accès retiré ?). "
                              "Demandez une nouvelle invitation, puis menu Réglages → Se connecter avec une invitation.",
                        "en": "The server no longer recognises this PC (access removed?). "
                              "Ask for a new invitation, then Settings menu → Connect with an invitation."},
    "bloque.disque_plein": {"fr": "Le serveur n'a plus assez de place. Les envois sont suspendus ; "
                                  "ils reprendront avec « Reprendre » une fois de la place libérée.",
                            "en": "The server is out of space. Sending is suspended; "
                                  "it will continue with “Resume” once space has been freed."},
    # ---- invitation
    "invit.titre": {"fr": "Se connecter au serveur", "en": "Connect to the server"},
    "invit.texte": {"fr": "Collez ici le lien d'invitation que l'on vous a donné (il commence par https:// "
                          "et contient un #). Il ne sert qu'une fois.",
                    "en": "Paste the invitation link you were given (it starts with https:// "
                          "and contains a #). It can only be used once."},
    "invit.exemple": {"fr": "https://serveur.exemple/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY",
                      "en": "https://server.example/#ABCDE-FGHIJ-KLMNO-PQRST-UVWXY"},
    "invit.valider": {"fr": "Se connecter", "en": "Connect"},
    "invit.invalide": {"fr": "Ce n'est pas un lien d'invitation valide.", "en": "This is not a valid invitation link."},
    "invit.refusee": {"fr": "Invitation refusée : déjà utilisée, expirée ou mal recopiée.",
                      "en": "Invitation refused: already used, expired or mistyped."},
    "invit.trop": {"fr": "Trop d'essais : réessayez dans une heure.", "en": "Too many attempts: try again in an hour."},
    "invit.reseau": {"fr": "Serveur injoignable : {detail}", "en": "Server unreachable: {detail}"},
    "invit.ok": {"fr": "Ce PC est maintenant autorisé à envoyer des fichiers.", "en": "This PC may now send files."},
    "invit.remplacer": {"fr": "Remplacer l'accès actuel de ce PC par une nouvelle invitation ?",
                        "en": "Replace this PC's current access with a new invitation?"},
    "invit.necessaire": {"fr": "Pour commencer, il faut une invitation.", "en": "To get started, you need an invitation."},
    # ---- menus
    "menu.fichier": {"fr": "&Fichier", "en": "&File"},
    "menu.quitter": {"fr": "Quitter", "en": "Quit"},
    "menu.reglages": {"fr": "&Réglages", "en": "&Settings"},
    "menu.invitation": {"fr": "Se connecter avec une invitation…", "en": "Connect with an invitation…"},
    "menu.langue": {"fr": "&Langue", "en": "&Language"},
    "menu.langue.auto": {"fr": "Automatique (langue du système)", "en": "Automatic (system language)"},
    "menu.langue.redemarrer": {"fr": "La nouvelle langue s'appliquera au prochain démarrage de Ramier.",
                               "en": "The new language will apply the next time Ramier starts."},
    "menu.aide": {"fr": "&Aide", "en": "&Help"},
    "menu.manuel": {"fr": "Manuel (PDF)", "en": "User guide (PDF)"},
    "menu.maj": {"fr": "Rechercher une mise à jour", "en": "Check for updates"},
    "menu.signaler": {"fr": "Signaler un problème…", "en": "Report a problem…"},
    "menu.rapports_auto": {"fr": "Envoi automatique des rapports d'incident", "en": "Send error reports automatically"},
    "menu.a_propos": {"fr": "À propos", "en": "About"},
    "a_propos.texte": {"fr": "<b>Ramier {version}</b><br>Envoi et réception de fichiers de toute taille par un serveur de dépôt.<br><br>"
                             "Chaque PC a sa propre clé (créée ici, jamais transmise) ; chaque morceau est vérifié "
                             "à l'arrivée, chaque fichier aussi.",
                       "en": "<b>Ramier {version}</b><br>Sending and receiving files of any size through a drop server.<br><br>"
                             "Each PC has its own key (created here, never sent); every chunk is checked "
                             "on arrival, every file too."},
    "manuel.absent": {"fr": "Le manuel est introuvable dans le dossier du programme.",
                      "en": "The user guide cannot be found in the program folder."},
    "quitter.en_cours": {"fr": "Des transferts sont en cours. Fermer Ramier ?\n\nRien n'est perdu : "
                               "ils reprendront là où ils en sont au prochain lancement.",
                         "en": "Transfers are in progress. Close Ramier?\n\nNothing is lost: "
                               "they will resume where they left off next time."},
    "dlg.oui": {"fr": "Oui", "en": "Yes"},
    "dlg.non": {"fr": "Non", "en": "No"},
    "dlg.annuler": {"fr": "Annuler", "en": "Cancel"},
    "duree.s": {"fr": "{s} s", "en": "{s} s"},
    "duree.min": {"fr": "{m} min {s:02d} s", "en": "{m} min {s:02d} s"},
    "duree.h": {"fr": "{h} h {m:02d} min", "en": "{h} h {m:02d} min"},
    "duree.j": {"fr": "{j} j {h} h", "en": "{j} d {h} h"},
    # ---- kit : rapports, mises à jour
    "accord.titre": {"fr": "Envoyer automatiquement un rapport si Ramier rencontre un problème ?",
                     "en": "Automatically send a report if Ramier runs into a problem?"},
    "accord.texte": {"fr": "Le rapport contient la version de Ramier et du système, le nom de l'ordinateur et "
                           "l'erreur. Jamais le contenu ni le nom de vos fichiers. Modifiable dans le menu Aide.",
                     "en": "The report contains the Ramier and system versions, the computer name and the error. "
                           "Never the content or names of your files. Can be changed in the Help menu."},
    "maj.titre": {"fr": "Mise à jour", "en": "Update"},
    "maj.recherche": {"fr": "Recherche d'une mise à jour…", "en": "Checking for updates…"},
    "maj.a_jour": {"fr": "Ramier {version} est à jour.", "en": "Ramier {version} is up to date."},
    "maj.dispo": {"fr": "La version {nouvelle} est disponible (vous avez la {version}).",
                  "en": "Version {nouvelle} is available (you have {version})."},
    "maj.installer": {"fr": "Installer maintenant", "en": "Install now"},
    "maj.non_verifiee": {"fr": "Impossible de vérifier s'il existe une mise à jour de Ramier {version}.",
                         "en": "Could not check whether an update of Ramier {version} exists."},
    "maj.page": {"fr": "Ouvrir la page", "en": "Open the page"},
    "maj.plus_tard": {"fr": "Plus tard", "en": "Later"},
    "maj.telechargement": {"fr": "Téléchargement de la mise à jour…", "en": "Downloading the update…"},
    "maj.verrou": {"fr": "Un fichier de Ramier est en cours d'utilisation : fermez les autres fenêtres de Ramier et réessayez.",
                   "en": "A Ramier file is in use: close the other Ramier windows and try again."},
    "maj.echec": {"fr": "La mise à jour a échoué : {erreur}", "en": "The update failed: {erreur}"},
    "maj.redemarre": {"fr": "Mise à jour installée : Ramier va redémarrer (les envois reprendront).",
                      "en": "Update installed: Ramier will now restart (transfers will resume)."},
    "maj.pas_pendant": {"fr": "La mise à jour attendra la fin des envois (ou une pause).",
                        "en": "The update will wait until transfers finish (or are paused)."},
    "signal.titre": {"fr": "Signaler un problème", "en": "Report a problem"},
    "signal.invite": {"fr": "Décrivez ce qui s'est passé :", "en": "Describe what happened:"},
    "signal.exemple": {"fr": "Par exemple : un fichier de 80 Go reste bloqué à 40 %, le message suivant est apparu…",
                       "en": "For example: an 80 GB file is stuck at 40%, the following message appeared…"},
    "signal.note": {"fr": "Le message part avec la version de Ramier et du système, et l'état des envois "
                          "(tailles et états, sans les noms de fichiers).",
                    "en": "The message is sent with the Ramier and system versions and the state of the transfers "
                          "(sizes and states, without file names)."},
    "signal.envoyer": {"fr": "Envoyer", "en": "Send"},
    "signal.merci": {"fr": "Merci", "en": "Thank you"},
    "signal.parti": {"fr": "Merci, le signalement est parti.", "en": "Thank you, the report was sent."},
    "signal.local": {"fr": "Pas de réseau : le signalement a été enregistré ici :\n{chemin}",
                     "en": "No network: the report was saved here:\n{chemin}"},
    "demarrage.echec": {"fr": "Le programme n'a pas pu démarrer.\n\n{erreur}\n\nDétails enregistrés dans :\n{chemin}",
                        "en": "The program could not start.\n\n{erreur}\n\nDetails saved in:\n{chemin}"},
    "cli.description": {"fr": "Ramier — envoyer et recevoir des fichiers par le serveur de dépôt",
                        "en": "Ramier — send and receive files through the drop server"},
}
