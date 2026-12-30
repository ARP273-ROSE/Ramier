# Journal des versions — Ramier

### 1.2.0

- Envoyer directement à un autre PC : si le serveur l'autorise, une liste « Envoyer à » permet de
  choisir le destinataire. Ramier indique quand le fichier a été récupéré ; le serveur n'en garde
  alors aucune copie. Tant qu'il attend, l'envoi peut être annulé.
- Send straight to another PC: if the server allows it, a “Send to” list lets you pick the
  recipient. Ramier shows when the file has been collected; the server then keeps no copy.
  While it is waiting, it can still be cancelled.

### 1.1.0

- Réception : Ramier récupère aussi les fichiers que le serveur propose à ce PC (onglet « Reçus »),
  avec les mêmes garanties que l'envoi : morceaux vérifiés, reprise après coupure, rien d'écrasé.
- Option « Démarrer avec Windows et rester près de l'horloge » pour recevoir sans y penser.
- Une seule fenêtre à la fois : relancer Ramier montre celle qui est déjà ouverte.
- Receiving: Ramier also fetches the files the server offers to this PC (“Received” tab), with the
  same guarantees as sending: checked chunks, resume after a cut, nothing overwritten.
- “Start with Windows and stay near the clock” option, to receive without thinking about it.
- One window at a time: starting Ramier again shows the one already open.

### 1.0.0

- Première version : envoi de fichiers et de dossiers de toute taille vers un serveur Ramier,
  en morceaux vérifiés (SHA-256), plusieurs envois en parallèle, reprise après coupure réseau
  ou fermeture de l'application, empreinte finale vérifiée avant rangement.
- First release: sends files and folders of any size to a Ramier server, in checked chunks
  (SHA-256), several transfers in parallel, resumes after a network cut or after closing the
  application, final fingerprint checked before the file is stored.
