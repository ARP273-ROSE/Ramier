# Ramier

**FR** — Envoyer des fichiers et des dossiers **de toute taille** depuis un PC vers un serveur
de dépôt, par Internet, sans rien perdre ni rien abîmer.

**EN** — Send files and folders **of any size** from a PC to a drop server over the Internet,
without losing or corrupting anything. *(English below.)*

## Ce que fait Ramier

- **Glisser-déposer** des fichiers ou des dossiers (l'arborescence est conservée).
- **Morceaux vérifiés** : chaque fichier part en morceaux de 16 Mio (réglable), chacun avec son
  empreinte SHA-256, vérifiée par le serveur avant d'être comptée. Le fichier entier a une
  empreinte finale, vérifiée avant d'être rangé. Un fichier modifié pendant l'envoi est détecté
  et renvoyé.
- **Parallèle** : 6 envois simultanés par défaut (1 à 16), sur tous les cœurs du processeur
  (lecture, empreintes et chiffrement TLS se font en parallèle).
- **Robuste** : coupure Internet, serveur redémarré, PC éteint, application fermée : tout reprend
  là où ça s'était arrêté, seuls les morceaux manquants repartent.
- **Sûr** : chaque PC a sa propre clé Ed25519, créée sur place (chiffrée par Windows sous
  Windows), jamais transmise. Chaque requête est signée, horodatée et à usage unique (pas de
  rejeu). L'accès se donne par une **invitation à usage unique** et se retire à tout moment.
- **Réception** (si le serveur l'autorise pour ce PC) : Ramier va chercher les fichiers déposés dans
  la boîte d'envoi du serveur, avec les mêmes garanties. Rien n'est ouvert côté PC.
- **D'un PC à l'autre** (si le serveur l'autorise) : choisir le destinataire dans « Envoyer à ». Lui
  seul reçoit le fichier, qui est effacé du serveur une fois récupéré.
- Empêche la mise en veille du PC pendant un envoi.
- Interface en français et en anglais, mises à jour automatiques signées, rapports d'incident
  (avec accord), manuel PDF (menu Aide).

## Installation

Windows : télécharger `Ramier-Setup.exe` dans la page
[Releases](https://github.com/ARP273-ROSE/Ramier/releases/latest) et l'exécuter (aucun droit
d'administrateur demandé). Une archive Linux (`.tar.gz`) est aussi publiée.

Au premier lancement, coller le **lien d'invitation** reçu (`https://…/#XXXXX-XXXXX-…`).

## Le serveur

Le dossier `serveur/` contient le serveur (Go, sans dépendance) et ses tests. Il est fait pour
tourner dans un conteneur verrouillé derrière un relais HTTPS :

```
ramier serveur                     # le service (variables RAMIER_DEPOT, RAMIER_ETAT, RAMIER_ECOUTE,
                                   #  RAMIER_RELAIS, RAMIER_URL_PUBLIQUE)
ramier inviter "PC salon" 72h      # crée une invitation à usage unique
ramier appareils                   # liste les PC autorisés
ramier revoquer <id>               # retire l'accès d'un PC
ramier envois                      # envois en cours
ramier reception <id> oui|non      # ce PC peut-il recevoir la boîte d'envoi (RAMIER_BOITE) ?
ramier expedition <id> oui|non     # ce PC peut-il envoyer aux PC qui reçoivent ?
ramier boite                       # fichiers en attente ou récupérés
```

La boîte d'envoi se monte en lecture seule : le service ne peut rien y modifier. Elle n'est relue que
lorsque son contenu change (un disque en veille y reste).

Les fichiers partiels sont écrits directement sur le disque de destination (`.ramier-en-cours/`),
puis renommés une fois vérifiés : aucune recopie, aucun espace temporaire ailleurs.

---

## English

- **Drag and drop** files or folders (the folder tree is kept).
- **Checked chunks**: every file is sent in 16 MiB chunks (adjustable), each with its SHA-256,
  checked by the server before it counts; a final fingerprint is checked before the file is
  stored. A file modified while being sent is detected and sent again.
- **Parallel**: 6 simultaneous transfers by default (1 to 16), using all CPU cores.
- **Robust**: Internet cut, server restart, PC switched off, application closed: everything
  resumes where it stopped; only missing chunks are sent again.
- **Secure**: each PC has its own Ed25519 key, created locally (encrypted by Windows on Windows),
  never sent. Every request is signed, timestamped and single-use (no replay). Access is granted
  by a **single-use invitation** and can be revoked at any time.
- **Receiving** (if the server allows it for this PC): Ramier fetches the files placed in the
  server's outbox, with the same guarantees. Nothing is opened on the PC side.
- **PC to PC** (if the server allows it): pick the recipient in “Send to”. Only that PC receives the
  file, which is erased from the server once collected.
- Keeps the PC awake while sending. French and English interface, signed automatic updates,
  crash reports (with consent), PDF user guide (Help menu).

Install: download `Ramier-Setup.exe` from
[Releases](https://github.com/ARP273-ROSE/Ramier/releases/latest). On first launch, paste the
**invitation link** you received.

Licence : MIT.
