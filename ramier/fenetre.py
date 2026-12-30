"""Fenêtre principale de Ramier."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt

from . import __version__, arriere_plan
from . import identite as I
from .i18n import duree, langue, octets, tr
from . import scelle, style
from .moteur import ARRIVES, DEPOSE, ERREUR, TERMINE, Moteur
from .protocole import Client, ErreurReseau, ErreurServeur, nom_du_poste
from .reception import R_TERMINE, Recepteur

NOM = "Ramier"
FINIS = (*ARRIVES, "recupere", R_TERMINE)
PLEIN = 10_000


def montrer_fichier(chemin: Path) -> None:
    """Ouvre le dossier du fichier, le fichier étant sélectionné (jamais ouvert)."""
    chemin = Path(chemin)
    if sys.platform == "win32" and chemin.exists() and '"' not in str(chemin):
        explorateur = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
        try:
            # une seule chaîne : l'Explorateur ne comprend pas les guillemets que poserait une liste
            subprocess.Popen(f'"{explorateur}" /select,"{chemin}"')
            return
        except OSError:
            pass
    QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(chemin.parent)))


class BarreDelegue(QtWidgets.QStyledItemDelegate):
    """Barre de progression dessinée dans la cellule : une vraie barre par
    ligne figerait la fenêtre sur un dossier de plusieurs milliers de fichiers."""

    def paint(self, p, option, index):
        super().paint(p, option, index)
        valeur = index.data(Qt.ItemDataRole.UserRole)
        if valeur is None:
            return
        cadre = QtCore.QRectF(option.rect).adjusted(6, 5, -6, -5)
        p.save()
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        contour = QtGui.QPainterPath()
        contour.addRoundedRect(cadre, 4, 4)
        p.fillPath(contour, QtGui.QColor(style.CARTE))
        p.setClipPath(contour)
        p.fillRect(QtCore.QRectF(cadre.x(), cadre.y(), cadre.width() * valeur / PLEIN, cadre.height()),
                   QtGui.QColor("#A9D3C5"))
        p.setClipping(False)
        p.setPen(QtGui.QColor(style.BORD))
        p.drawPath(contour)
        p.setPen(QtGui.QColor(style.ENCRE))
        p.drawText(cadre, Qt.AlignmentFlag.AlignCenter, f"{valeur * 100 // PLEIN} %")
        p.restore()


class ZoneDepot(QtWidgets.QFrame):
    """Grande zone où l'on lâche fichiers et dossiers."""
    deposes = QtCore.pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("depot")
        self.setAcceptDrops(True)
        self.setMinimumHeight(130)
        lo = QtWidgets.QVBoxLayout(self)
        lo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.titre = QtWidgets.QLabel(tr("zone.deposer"))
        self.titre.setObjectName("depot_titre")
        self.titre.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.addWidget(self.titre)
        ou = QtWidgets.QLabel(tr("zone.ou"))
        ou.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ou.setObjectName("sous_titre")
        lo.addWidget(ou)
        boutons = QtWidgets.QHBoxLayout()
        boutons.addStretch()
        self.b_fichiers = QtWidgets.QPushButton(tr("bouton.fichiers"))
        self.b_dossier = QtWidgets.QPushButton(tr("bouton.dossier"))
        boutons.addWidget(self.b_fichiers)
        boutons.addWidget(self.b_dossier)
        boutons.addStretch()
        lo.addLayout(boutons)

    def _survol(self, oui: bool):
        self.setProperty("survol", oui)
        self.style().unpolish(self)
        self.style().polish(self)

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            self._survol(True)

    def dragLeaveEvent(self, ev):
        self._survol(False)

    def dropEvent(self, ev):
        self._survol(False)
        chemins = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
        if chemins:
            ev.acceptProposedAction()
            self.deposes.emit(chemins)


class FenetrePrincipale(QtWidgets.QMainWindow):
    _maj_signal = QtCore.pyqtSignal(object, bool)
    _evenement = QtCore.pyqtSignal(str, object, dict)
    _connexion_signal = QtCore.pyqtSignal(object)
    _ajoutes = QtCore.pyqtSignal(int, object)

    def __init__(self, dossier: Path):
        super().__init__()
        self.dossier = Path(dossier)
        self.reglages = QtCore.QSettings("ARP273-ROSE", NOM)
        self.moteur: Moteur | None = None
        self.recepteur: Recepteur | None = None
        self.instance = None                # posée par run.py
        self.plateau: QtWidgets.QSystemTrayIcon | None = None
        self._quitter = False
        self._recus_a_annoncer: list = []
        self._nb_recus = 0
        self._destinataires = self._lire_destinataires()
        self._annonce_jusqua = 0.0
        self._analyses = 0                  # dossiers en cours de lecture
        self.identite = I.charger(self.dossier)
        self._lignes: list = []
        self._lignes_recus: list = []
        self._infos_serveur = ""
        self.setWindowTitle(NOM)
        self.resize(980, 640)
        self._construire()
        self._construire_menus()
        self._evenement.connect(self._sur_evenement)
        self._connexion_signal.connect(self._sur_connexion)
        self.minuteur = QtCore.QTimer(self)
        self.minuteur.timeout.connect(self._tic)
        self.minuteur.start(100)
        self._ajoutes.connect(self._apres_ajout)
        self.minuteur_serveur = QtCore.QTimer(self)     # destinataires, place libre, fichiers récupérés
        self.minuteur_serveur.timeout.connect(self._verifier_connexion)
        self.minuteur_serveur.start(60_000)
        if self.identite:
            self._demarrer_moteur()
        if self._arriere_plan_voulu():
            self._poser_plateau()
        self._rafraichir()

    # ------------------------------------------------------------ construction
    def _construire(self):
        centre = QtWidgets.QWidget()
        lo = QtWidgets.QVBoxLayout(centre)
        lo.setContentsMargins(18, 12, 18, 10)
        entete = QtWidgets.QHBoxLayout()
        logo = Path(__file__).resolve().parent.parent / "logo_64.png"
        if logo.exists():
            image = QtWidgets.QLabel()
            image.setPixmap(QtGui.QPixmap(str(logo)).scaledToHeight(
                48, Qt.TransformationMode.SmoothTransformation))
            entete.addWidget(image)
        textes = QtWidgets.QVBoxLayout()
        titre = QtWidgets.QLabel(NOM)
        titre.setObjectName("titre")
        textes.addWidget(titre)
        sous = QtWidgets.QLabel(tr("app.sous_titre"))
        sous.setObjectName("sous_titre")
        textes.addWidget(sous)
        entete.addLayout(textes, 1)
        lo.addLayout(entete)

        self.bandeau = QtWidgets.QLabel()
        self.bandeau.setObjectName("bandeau")
        self.bandeau.setWordWrap(True)
        self.bandeau.hide()
        lo.addWidget(self.bandeau)

        self.zone = ZoneDepot()
        self.zone.deposes.connect(self._ajouter_apres_depot)
        self.zone.b_fichiers.clicked.connect(self._choisir_fichiers)
        self.zone.b_dossier.clicked.connect(self._choisir_dossier)
        lo.addWidget(self.zone)

        self.table = self._nouvelle_table()
        self.table.customContextMenuRequested.connect(self._menu_ligne)
        self.table_recus = self._nouvelle_table()
        self.table_recus.cellDoubleClicked.connect(self._montrer_recu)
        self.onglets = QtWidgets.QTabWidget()
        self.onglets.addTab(self.table, tr("onglet.envois"))
        page = QtWidgets.QWidget()
        lp = QtWidgets.QVBoxLayout(page)
        lp.setContentsMargins(0, 6, 0, 0)
        ligne = QtWidgets.QHBoxLayout()
        self.l_reception = QtWidgets.QLabel()
        self.l_reception.setObjectName("sous_titre")
        ligne.addWidget(self.l_reception, 1)
        self.b_verifier = QtWidgets.QPushButton(tr("recep.verifier"))
        self.b_verifier.clicked.connect(lambda: self.recepteur and self.recepteur.verifier())
        ligne.addWidget(self.b_verifier)
        self.b_ouvrir = QtWidgets.QPushButton(tr("recep.ouvrir"))
        self.b_ouvrir.clicked.connect(self._ouvrir_reception)
        ligne.addWidget(self.b_ouvrir)
        lp.addLayout(ligne)
        lp.addWidget(self.table_recus, 1)
        self.onglets.addTab(page, tr("onglet.recus"))
        lo.addWidget(self.onglets, 1)
        self._montrer_onglet_recus(False)
        self.barre = QtWidgets.QProgressBar()
        self.barre.setRange(0, PLEIN)
        self.barre.setTextVisible(False)
        self._glisse = QtCore.QPropertyAnimation(self.barre, b"value", self)
        self._glisse.setDuration(200)
        lo.addWidget(self.barre)
        bas = QtWidgets.QHBoxLayout()
        self.resume = QtWidgets.QLabel()
        self.resume.setObjectName("resume")
        bas.addWidget(self.resume, 1)
        self.b_nettoyer = QtWidgets.QPushButton(tr("bouton.nettoyer"))
        self.b_nettoyer.clicked.connect(self._nettoyer)
        bas.addWidget(self.b_nettoyer)
        self.b_pause = QtWidgets.QPushButton(tr("bouton.pause"))
        self.b_pause.setObjectName("principal")
        self.b_pause.clicked.connect(self._basculer_pause)
        bas.addWidget(self.b_pause)
        lo.addLayout(bas)
        self.setCentralWidget(centre)
        self.setAcceptDrops(True)

    @staticmethod
    def _nouvelle_table() -> QtWidgets.QTableWidget:
        table = QtWidgets.QTableWidget(0, 4)
        table.setHorizontalHeaderLabels([tr("col.fichier"), tr("col.taille"), tr("col.progression"), tr("col.etat")])
        en = table.horizontalHeader()
        en.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for c, l in ((1, 100), (2, 220), (3, 200)):
            en.setSectionResizeMode(c, QtWidgets.QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(c, l)
        table.verticalHeader().hide()
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.setAcceptDrops(False)
        table.setItemDelegateForColumn(2, BarreDelegue(table))
        return table

    # la fenêtre entière accepte aussi le dépôt (pas seulement la zone)
    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()

    def dropEvent(self, ev):
        chemins = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
        if chemins:
            self._ajouter_apres_depot(chemins)

    def _ajouter_apres_depot(self, chemins: list):
        # le dépôt doit être fini avant toute question, sinon l'Explorateur reste bloqué
        QtCore.QTimer.singleShot(0, lambda: (self.activateWindow(), self.ajouter(chemins)))

    def _construire_menus(self):
        m = self.menuBar().addMenu(tr("menu.fichier"))
        m.addAction(tr("bouton.fichiers"), self._choisir_fichiers).setShortcut("Ctrl+O")
        m.addAction(tr("bouton.dossier"), self._choisir_dossier).setShortcut("Ctrl+D")
        m.addSeparator()
        m.addAction(tr("menu.quitter"), self.quitter).setShortcut("Ctrl+Q")

        r = self.menuBar().addMenu(tr("menu.reglages"))
        self.act_recevoir = r.addAction(tr("menu.recevoir"))
        self.act_recevoir.setCheckable(True)
        self.act_recevoir.setChecked(self.reglages.value("recevoir", True, type=bool))
        self.act_recevoir.toggled.connect(self._basculer_reception)
        r.addAction(tr("menu.dossier_reception"), self._choisir_reception)
        if arriere_plan.disponible():
            self.act_arriere_plan = r.addAction(tr("menu.arriere_plan"))
            self.act_arriere_plan.setCheckable(True)
            self.act_arriere_plan.setChecked(self._arriere_plan_voulu())
            self.act_arriere_plan.toggled.connect(self._basculer_arriere_plan)
        r.addSeparator()
        r.addAction(tr("menu.invitation"), self.demander_invitation)

        lg = self.menuBar().addMenu(tr("menu.langue"))
        groupe = QtGui.QActionGroup(self)
        actuel = self.reglages.value("langue", "auto", type=str)
        for code, libelle in (("auto", tr("menu.langue.auto")), ("fr", "Français"), ("en", "English")):
            a = lg.addAction(libelle)
            a.setCheckable(True)
            a.setChecked(code == actuel)
            groupe.addAction(a)
            a.triggered.connect(lambda _=False, c=code: self._changer_langue(c))

        aide = self.menuBar().addMenu(tr("menu.aide"))
        aide.addAction(tr("menu.manuel"), self._ouvrir_manuel).setShortcut("F1")
        aide.addSeparator()
        aide.addAction(tr("menu.maj"), lambda: self._check_update(manual=True))
        aide.addAction(tr("menu.signaler"), self._signaler_probleme)
        self.act_autoreport = aide.addAction(tr("menu.rapports_auto"))
        self.act_autoreport.setCheckable(True)
        try:
            import reporting
            self.act_autoreport.setChecked(reporting.consentement() is True)
        except Exception:
            self.act_autoreport.setEnabled(False)
        self.act_autoreport.toggled.connect(self._basculer_rapports)
        aide.addSeparator()
        aide.addAction(tr("menu.a_propos"), self._a_propos)

    # ------------------------------------------------------------ moteur
    @property
    def en_cours(self) -> bool:
        if self._analyses or self.recepteur is not None and self.recepteur.en_cours:
            return True
        if self.moteur is None:
            return False
        b = self.moteur.bilan()
        return b["actif"] and not b["pause"]

    def _demarrer_moteur(self):
        client = Client(self.identite.serveur, self.identite)
        self.moteur = Moteur(client, self.dossier, rappel=lambda e, t=None, **k: self._evenement.emit(e, t, k))
        self.moteur.demarrer()
        self.recepteur = Recepteur(Client(self.identite.serveur, self.identite), self.dossier,
                                   self._dossier_reception(), actif=self.act_recevoir.isChecked(),
                                   rappel=lambda e, t=None, **k: self._evenement.emit(e, t, k))
        self.recepteur.demarrer()
        self._verifier_connexion()

    def _verifier_connexion(self):
        """Demande au serveur qui nous sommes et la place libre (en fond)."""
        if not self.identite:
            return
        ident, moteur = self.identite, self.moteur

        def travail():
            try:
                if moteur:
                    moteur.suivre_colis()
                self._connexion_signal.emit(Client(ident.serveur, ident, delai=20).moi())
            except (ErreurReseau, ErreurServeur) as e:
                self._connexion_signal.emit(e)

        threading.Thread(target=travail, daemon=True, name="ramier-moi").start()

    def _sur_connexion(self, rep):
        hote = QtCore.QUrl(self.identite.serveur).host() if self.identite else ""
        if isinstance(rep, ErreurServeur) and rep.statut in (401, 403):
            self._sur_evenement("identite", None, {})
        elif isinstance(rep, Exception):
            self._infos_serveur = tr("etat.injoignable", detail=str(rep)[:80])
        else:
            self._infos_serveur = tr("etat.connecte", serveur=hote, libre=octets(rep.get("libre", 0)))
            self._maj_destinataires(rep.get("destinataires") or [])

    def _maj_destinataires(self, liste: list):
        # La clé d'un PC ne change jamais : elle est retenue la première fois, et
        # une autre clé pour le même PC (serveur compromis ?) l'écarte de la liste.
        voulu, connues = [], dict(self._cles_connues)
        for d in liste:
            # < et > ôtés : Qt interpréterait du HTML dans une bulle d'aide
            ident, cle = str(d["id"]), str(d.get("cle", ""))
            nom = str(d["nom"]).translate({60: None, 62: None})[:80]
            if connues.setdefault(ident, cle) == cle:
                voulu.append((ident, nom, cle))
            else:
                self._annoncer(tr("dest.cle_changee", nom=nom), 60)
        if voulu == self._destinataires and connues == self._cles_connues:
            return
        self._destinataires, self._cles_connues = voulu, connues
        # retenu : au lancement suivant, la question est posée même avant la réponse du serveur
        try:
            (self.dossier / "destinataires.json").write_text(
                json.dumps({"liste": voulu, "cles": connues}), encoding="utf-8")
        except OSError:
            pass

    def _lire_destinataires(self) -> list:
        self._cles_connues = {}
        try:
            d = json.loads((self.dossier / "destinataires.json").read_text(encoding="utf-8"))
            liste = [(str(i), str(n), str(c)) for i, n, c in d["liste"]]
            self._cles_connues = {str(k): str(v) for k, v in d["cles"].items()}
            return liste
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return []

    def _demander_destinataire(self, chemins: list):
        """(identifiant, nom, clé) du PC choisi, des vides pour le serveur, None si annulé."""
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(tr("dest.titre"))
        dlg.setMinimumWidth(420)
        lo = QtWidgets.QVBoxLayout(dlg)
        nom = Path(chemins[0]).name
        texte = QtWidgets.QLabel(tr("dest.question", nom=nom) if len(chemins) == 1 else
                                 tr("dest.question_plusieurs", nom=nom, n=len(chemins) - 1))
        texte.setTextFormat(Qt.TextFormat.PlainText)
        texte.setWordWrap(True)
        lo.addWidget(texte)
        choix = []

        def choisir(valeur):
            choix.append(valeur)
            dlg.accept()

        hote = QtCore.QUrl(self.identite.serveur).host()
        for ident, libelle, cle in [*self._destinataires, ("", tr("dest.serveur", serveur=hote), "")]:
            # « & » doublé : Qt en ferait un raccourci clavier
            b = QtWidgets.QPushButton(libelle.replace("&", "&&"))
            b.setMinimumHeight(40)
            b.setAutoDefault(False)     # Entrée ne choisit pas à votre place
            if cle:
                b.setToolTip(tr("dest.code", code=scelle.code_poste(base64.b64decode(cle))))
            b.clicked.connect(lambda _=False, v=(ident, libelle if ident else "", cle): choisir(v))
            lo.addWidget(b)
        lo.addSpacing(8)
        annuler = QtWidgets.QPushButton(tr("dlg.annuler"))
        annuler.setAutoDefault(False)
        annuler.clicked.connect(dlg.reject)
        lo.addWidget(annuler, 0, Qt.AlignmentFlag.AlignRight)
        dlg.setFocus()
        dlg.exec()
        return choix[0] if choix else None

    def _sur_evenement(self, nature: str, tache, info: dict):
        if nature == "identite":
            self._montrer_bandeau(tr("bloque.identite"))
        elif nature == "disque_plein":
            self._montrer_bandeau(tr("bloque.disque_plein"))
            self.moteur.pause(True)
        elif nature == "en_ligne":
            self._verifier_connexion()
        elif nature == "termine":
            if self.moteur and not self.moteur.bilan()["actif"]:
                QtWidgets.QApplication.alert(self)
                self._verifier_connexion()

        elif nature == "recupere":
            texte = tr("dest.recupere", nom=tache.pour_nom, fichier=Path(tache.dest).name)
            self._annoncer(texte)
            if self.plateau:
                self.plateau.showMessage(NOM, texte)
        elif nature == "reception_autorisee":
            self._montrer_onglet_recus(self.recepteur.autorise)
        elif nature == "recu":
            if not self._recus_a_annoncer:          # une annonce pour toute une rafale
                QtCore.QTimer.singleShot(3000, self._annoncer_recus)
            self._recus_a_annoncer.append(tache)

    # ------------------------------------------------------------ réception
    def _montrer_onglet_recus(self, oui: bool):
        self.onglets.setTabVisible(1, oui)
        self.onglets.tabBar().setVisible(oui)

    def _dossier_reception(self) -> Path:
        choisi = self.reglages.value("dossier_reception", "", type=str)
        if choisi:
            return Path(choisi)
        base = QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.DownloadLocation)
        dossier = Path(base or Path.home()) / tr("recep.nom_dossier")
        # retenu : changer de langue ne doit pas changer de dossier
        self.reglages.setValue("dossier_reception", str(dossier))
        return dossier

    def _choisir_reception(self):
        if self.recepteur and self.recepteur.en_cours:
            QtWidgets.QMessageBox.information(self, NOM, tr("menu.dossier_occupe"))
            return
        d = QtWidgets.QFileDialog.getExistingDirectory(self, tr("menu.dossier_reception"),
                                                       str(self._dossier_reception().parent))
        if d:
            self.reglages.setValue("dossier_reception", d)
            if self.recepteur:
                self.recepteur.changer_destination(Path(d))
            self._rafraichir()

    def _basculer_reception(self, oui: bool):
        self.reglages.setValue("recevoir", bool(oui))
        if self.recepteur:
            self.recepteur.activer(bool(oui))
        self._rafraichir()

    def _ouvrir_reception(self):
        d = self._dossier_reception()
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(d)))

    def _montrer_recu(self, ligne: int, _colonne: int):
        """Double-clic : montre le fichier reçu dans son dossier, sans l'ouvrir."""
        ident = self.table_recus.item(ligne, 0).data(Qt.ItemDataRole.UserRole)
        r = self.recepteur.receptions.get(ident) if self.recepteur else None
        if r and r.chemin_final:
            montrer_fichier(Path(r.chemin_final))

    def _annoncer_recus(self):
        recus, self._recus_a_annoncer = self._recus_a_annoncer, []
        if not recus:
            return
        texte = (tr("recep.arrive", nom=Path(recus[0].chemin_final).name) if len(recus) == 1
                 else tr("recep.arrives", n=len(recus)))
        if self.plateau:
            self.plateau.showMessage(NOM, texte)
        self._annoncer(texte)
        QtWidgets.QApplication.alert(self)

    # ------------------------------------------------------------ arrière-plan
    def _arriere_plan_voulu(self) -> bool:
        return arriere_plan.disponible() and self.reglages.value("arriere_plan", False, type=bool)

    def _basculer_arriere_plan(self, oui: bool):
        if not arriere_plan.definir_demarrage(bool(oui)):
            QtWidgets.QMessageBox.warning(self, NOM, tr("menu.arriere_plan.echec"))
            self.act_arriere_plan.blockSignals(True)
            self.act_arriere_plan.setChecked(not oui)
            self.act_arriere_plan.blockSignals(False)
            return
        self.reglages.setValue("arriere_plan", bool(oui))
        if oui:
            self._poser_plateau()
            QtWidgets.QMessageBox.information(self, NOM, tr("menu.arriere_plan.ok"))
        elif self.plateau:
            self.plateau.hide()
            self.plateau = None
            QtWidgets.QApplication.setQuitOnLastWindowClosed(True)

    def _poser_plateau(self):
        if self.plateau or not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        logo = Path(__file__).resolve().parent.parent / "logo.png"
        self.plateau = QtWidgets.QSystemTrayIcon(QtGui.QIcon(str(logo)), self)
        self.plateau.setToolTip(NOM)
        menu = QtWidgets.QMenu(self)
        menu.addAction(tr("tray.ouvrir"), self.montrer)
        menu.addAction(tr("recep.ouvrir"), self._ouvrir_reception)
        menu.addSeparator()
        menu.addAction(tr("menu.quitter"), self.quitter)
        self.plateau.setContextMenu(menu)
        self.plateau.activated.connect(
            lambda r: self.montrer() if r != QtWidgets.QSystemTrayIcon.ActivationReason.Context else None)
        self.plateau.messageClicked.connect(self._ouvrir_reception)
        self.plateau.show()
        QtWidgets.QApplication.setQuitOnLastWindowClosed(False)

    def montrer(self, fichiers=None):
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        if fichiers:
            self.ajouter(fichiers)

    def quitter(self):
        self._quitter = True
        if self.close():
            QtWidgets.QApplication.quit()
        self._quitter = False

    def _annoncer(self, texte: str, secondes: float = 6.0):
        """Message bref en bas : le rafraîchissement ne l'efface pas avant."""
        self._annonce_jusqua = time.monotonic() + secondes
        self.statusBar().showMessage(texte)

    def _montrer_bandeau(self, texte: str):
        self.bandeau.setText(texte)
        self.bandeau.show()

    # ------------------------------------------------------------ ajout
    def ajouter(self, chemins: list):
        if not self.identite or self.moteur is None:
            if not self.demander_invitation():
                return
        pour = ("", "", "")
        if self._destinataires:
            pour = self._demander_destinataire(chemins)
            if pour is None:
                return
        moteur = self.moteur
        self._analyses += 1

        def travail():      # un gros dossier se lit longtemps : jamais dans le fil de la fenêtre
            n, taille = 0, 0
            try:
                n, taille = moteur.ajouter(chemins, *pour)
            finally:
                self._ajoutes.emit(n, taille)

        threading.Thread(target=travail, daemon=True, name="ramier-ajout").start()

    def _apres_ajout(self, n: int, taille):
        self._analyses -= 1
        self._annoncer(tr("ajout.fait", n=n, taille=octets(taille)) if n else tr("ajout.rien"))
        self._rafraichir()

    def _choisir_fichiers(self):
        noms, _ = QtWidgets.QFileDialog.getOpenFileNames(self, tr("bouton.fichiers"), self._dernier_dossier())
        if noms:
            self.reglages.setValue("dernier_dossier", str(Path(noms[0]).parent))
            self.ajouter(noms)

    def _choisir_dossier(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, tr("bouton.dossier"), self._dernier_dossier())
        if d:
            self.reglages.setValue("dernier_dossier", str(Path(d).parent))
            self.ajouter([d])

    def _dernier_dossier(self) -> str:
        return self.reglages.value("dernier_dossier", str(Path.home()), type=str)

    # ------------------------------------------------------------ invitation
    def demander_invitation(self) -> bool:
        if self.identite and not self._question(tr("invit.remplacer")):
            return False
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(tr("invit.titre"))
        dlg.resize(620, 200)
        lo = QtWidgets.QVBoxLayout(dlg)
        texte = QtWidgets.QLabel(tr("invit.texte"))
        texte.setWordWrap(True)
        lo.addWidget(texte)
        champ = QtWidgets.QLineEdit()
        champ.setPlaceholderText(tr("invit.exemple"))
        presse = QtWidgets.QApplication.clipboard().text().strip()
        if I.lire_invitation(presse):
            champ.setText(presse)
        lo.addWidget(champ)
        erreur = QtWidgets.QLabel()
        erreur.setObjectName("erreur")
        erreur.setWordWrap(True)
        lo.addWidget(erreur)
        btns = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                          | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText(tr("invit.valider"))
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText(tr("dlg.annuler"))
        lo.addWidget(btns)
        btns.rejected.connect(dlg.reject)

        def valider():
            lu = I.lire_invitation(champ.text())
            if not lu:
                erreur.setText(tr("invit.invalide"))
                return
            base, code = lu
            QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                ident = self._en_fond(dlg, lambda: I.appairer(base, code, nom_du_poste()))
            except ErreurServeur as e:
                erreur.setText(tr("invit.serveur_faux") if e.motif == "cle_serveur" else
                               tr("invit.trop") if e.statut == 429 else
                               tr("invit.refusee") if e.statut == 403 else tr("invit.reseau", detail=str(e)))
                return
            except ErreurReseau as e:
                erreur.setText(tr("invit.reseau", detail=str(e)[:120]))
                return
            finally:
                QtWidgets.QApplication.restoreOverrideCursor()
            I.enregistrer(self.dossier, ident)
            self.identite = ident
            dlg.accept()

        btns.accepted.connect(valider)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return False
        self.bandeau.hide()
        if self.moteur is None:
            self._demarrer_moteur()
        else:
            self.moteur.client = Client(self.identite.serveur, self.identite)
            self.moteur.debloquer()
            self.recepteur.client = Client(self.identite.serveur, self.identite)
            self.recepteur.verifier()
            self._verifier_connexion()
        QtWidgets.QMessageBox.information(self, NOM, tr("invit.ok"))
        return True

    @staticmethod
    def _en_fond(dlg, f):
        """Exécute f hors du fil de la fenêtre, qui reste vivante, et rend son résultat."""
        boucle, rendu = QtCore.QEventLoop(), {}

        def travail():
            try:
                rendu["ok"] = f()
            except Exception as e:  # noqa: BLE001 — relevée ci-dessous
                rendu["erreur"] = e

        fil = threading.Thread(target=travail, daemon=True, name="ramier-invitation")
        guet = QtCore.QTimer()
        guet.timeout.connect(lambda: fil.is_alive() or boucle.quit())
        guet.start(50)
        dlg.setEnabled(False)
        fil.start()
        try:
            boucle.exec()
        finally:
            dlg.setEnabled(True)
        if "erreur" in rendu:
            raise rendu["erreur"]
        return rendu["ok"]

    # ------------------------------------------------------------ affichage
    def _tic(self):
        """10 images par seconde, sauf si personne ne regarde ou si la liste est énorme."""
        self._tour = getattr(self, "_tour", 0) + 1
        lent = not self.isVisible() or self.isMinimized() or (self.moteur and len(self.moteur.taches) > 1000)
        if not lent or self._tour % 5 == 0:
            self._rafraichir()

    def _rafraichir(self):
        if self.moteur is None:
            self.resume.setText(tr("invit.necessaire"))
            self.b_pause.setEnabled(False)
            self.b_nettoyer.setEnabled(False)
            return
        with self.moteur.verrou:
            taches = [(t.ident, f"{t.dest}  →  {t.pour_nom}" if t.pour else t.dest, t.taille, t.avance,
                       "recupere" if t.pour and t.etat == TERMINE else t.etat, t.erreur,
                       "" if t.pour else t.chemin_final)
                      for t in self.moteur.taches]
        b = self.moteur.bilan()
        vitesse = self.moteur.vitesse()
        self._lignes = self._remplir(self.table, self._lignes, taches)
        self._rafraichir_recus()
        if self._analyses:              # taille inconnue : la barre défile
            self.barre.setRange(0, 0)
        else:
            self.barre.setRange(0, PLEIN)
            self._glisser(int(PLEIN * b["fait"] / b["total"]) if b["total"] else self._avance_recus())
        if self._analyses:
            texte = tr("ajout.analyse")
        elif not b["fichiers"]:
            texte = tr("bilan.vide")
        elif b["pause"]:
            texte = tr("bilan.pause")
        elif not b["actif"]:
            texte = tr("bilan.fini") if not b["erreurs"] else tr("bilan.erreurs", erreurs=b["erreurs"])
        elif vitesse > 0:
            texte = tr("bilan.progres", fait=octets(b["fait"]), total=octets(b["total"]),
                       vitesse=octets(vitesse), reste=duree((b["total"] - b["fait"]) / vitesse))
        else:
            texte = tr("bilan.progres_sans_vitesse", fait=octets(b["fait"]), total=octets(b["total"]))
        if b["fichiers"]:
            texte += "  ·  " + tr("bilan.fichiers", termines=b["termines"], fichiers=b["fichiers"])
        self.resume.setText(texte)
        if b["hors_ligne"] and not b["pause"]:
            self.statusBar().showMessage(tr("etat.hors_ligne", s=int(b["attente"]) + 1))
        elif self._infos_serveur and time.monotonic() > self._annonce_jusqua:
            self.statusBar().showMessage(self._infos_serveur)
        self.b_pause.setEnabled(b["actif"] or b["pause"])
        self.b_pause.setText(tr("bouton.reprendre") if b["pause"] else tr("bouton.pause"))
        self.b_nettoyer.setEnabled(b["termines"] > 0 or self._nb_recus > 0)
        if not b["bloque"] and self.bandeau.isVisible() and not b["pause"]:
            self.bandeau.hide()

    def _rafraichir_recus(self):
        with self.recepteur.verrou:
            recus = [(r.ident, r.chemin, r.taille, r.avance, r.etat, r.erreur, "")
                     for r in self.recepteur.receptions.values()]
        self._nb_recus = sum(x[4] == R_TERMINE for x in recus)
        self._lignes_recus = self._remplir(self.table_recus, self._lignes_recus, recus)
        self.l_reception.setText(tr("recep.dossier", dossier=self.recepteur.destination) if self.recepteur.actif
                                 else tr("recep.suspendue"))
        titre = tr("onglet.recus") + (f" ({len(recus)})" if recus else "")
        if self.onglets.tabText(1) != titre:
            self.onglets.setTabText(1, titre)

    def _glisser(self, valeur: int):
        """La barre glisse vers sa nouvelle valeur au lieu de sauter."""
        if valeur < self.barre.value() or not self.isVisible():
            self._glisse.stop()
            self.barre.setValue(valeur)
        elif valeur != self._glisse.endValue() or self._glisse.state() != self._glisse.State.Running:
            self._glisse.stop()
            self._glisse.setStartValue(self.barre.value())
            self._glisse.setEndValue(valeur)
            self._glisse.start()

    def _avance_recus(self) -> int:
        with self.recepteur.verrou:
            l = [(r.taille, r.taille if r.etat == R_TERMINE else r.avance) for r in self.recepteur.receptions.values()]
        total = sum(x[0] for x in l)
        return int(PLEIN * sum(x[1] for x in l) / total) if total else 0

    def _remplir(self, table, avant: list, taches: list) -> list:
        """Met la table à jour en ne touchant qu'à ce qui a changé."""
        if [t[0] for t in avant] != [t[0] for t in taches[:len(avant)]]:
            table.setRowCount(0)
            avant = []
        if len(avant) != len(taches):
            table.setRowCount(len(taches))
        for i, tache in enumerate(taches):
            neuf = i >= len(avant)
            if not neuf and avant[i] == tache:
                continue
            ident, dest, taille, avance, etat, erreur, final = tache
            if neuf:
                item = QtWidgets.QTableWidgetItem(dest)
                item.setData(Qt.ItemDataRole.UserRole, ident)
                item.setToolTip(dest)
                table.setItem(i, 0, item)
                t = QtWidgets.QTableWidgetItem(octets(taille))
                t.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(i, 1, t)
                table.setItem(i, 2, QtWidgets.QTableWidgetItem())
                table.setItem(i, 3, QtWidgets.QTableWidgetItem())
            elif avant[i][2] != taille:
                table.item(i, 1).setText(octets(taille))
            # 100 % seulement quand l'autre bout a confirmé
            table.item(i, 2).setData(Qt.ItemDataRole.UserRole, PLEIN if etat in FINIS else
                                     min(PLEIN * 99 // 100, PLEIN * avance // taille) if taille else 0)
            texte = tr(erreur) if etat == ERREUR and erreur else tr("etat." + etat)
            cellule = table.item(i, 3)
            if cellule.text() != texte:
                cellule.setText(texte)
                cellule.setForeground(QtGui.QColor("#B3261E" if etat == ERREUR else
                                                   "#8A6A1F" if etat == DEPOSE else
                                                   "#2E8B6E" if etat in FINIS else "#22272E"))
            if etat in FINIS and final and final != dest:
                table.item(i, 0).setToolTip(f"{dest} → {final}")
        return taches

    def _menu_ligne(self, pos):
        ligne = self.table.rowAt(pos.y())
        if ligne < 0 or self.moteur is None:
            return
        ident = self.table.item(ligne, 0).data(Qt.ItemDataRole.UserRole)
        with self.moteur.verrou:
            t = self.moteur._trouver(ident)
            if t is None:
                return
            etat, source = t.etat, t.source
        menu = QtWidgets.QMenu(self)
        if etat == ERREUR:
            menu.addAction(tr("menu.relancer"), lambda: self.moteur.relancer(ident))
        if etat not in (TERMINE, "annule"):
            menu.addAction(tr("menu.annuler"), lambda: self.moteur.annuler(ident))
        menu.addAction(tr("menu.montrer"), lambda: montrer_fichier(Path(source)))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _basculer_pause(self):
        if self.moteur is None:
            return
        reprise = self.moteur.en_pause
        if reprise and self.moteur.bloque:
            self.moteur.debloquer()
        self.moteur.pause(not reprise)
        self._rafraichir()

    def _nettoyer(self):
        if self.moteur:
            self.moteur.retirer_terminees()
            self.recepteur.retirer_terminees()
            self._rafraichir()

    def _question(self, texte: str) -> bool:
        """Oui / Non dans la langue de l'interface (les boutons standard de Qt
        resteraient en anglais : aucune traduction de Qt n'est embarquée)."""
        boite = QtWidgets.QMessageBox(self)
        boite.setWindowTitle(NOM)
        boite.setIcon(QtWidgets.QMessageBox.Icon.Question)
        boite.setText(texte)
        oui = boite.addButton(tr("dlg.oui"), QtWidgets.QMessageBox.ButtonRole.YesRole)
        non = boite.addButton(tr("dlg.non"), QtWidgets.QMessageBox.ButtonRole.NoRole)
        boite.setDefaultButton(non)
        boite.exec()
        return boite.clickedButton() is oui

    # ------------------------------------------------------------ fermeture
    def closeEvent(self, ev):
        if self.plateau and not self._quitter:
            ev.ignore()
            self.hide()
            return
        if self.en_cours:
            if not self._question(tr("quitter.en_cours")):
                ev.ignore()
                return
        self._arreter_moteurs()
        if self.plateau:
            self.plateau.hide()
        super().closeEvent(ev)

    def _arreter_moteurs(self):
        if self.recepteur:
            self.recepteur.arreter(attendre=3.0)
        if self.moteur:
            self.moteur.arreter(attendre=3.0)

    # ------------------------------------------------------------ aide
    def _ouvrir_manuel(self):
        docs = Path(__file__).resolve().parent.parent / "docs"
        try:
            import interface_kit
            if interface_kit.ouvrir_manuel([docs], langue()):
                return
        except Exception:
            pass
        QtWidgets.QMessageBox.information(self, NOM, tr("manuel.absent"))

    def _changer_langue(self, code: str):
        self.reglages.setValue("langue", code)
        QtWidgets.QMessageBox.information(self, NOM, tr("menu.langue.redemarrer"))

    def _a_propos(self):
        boite = QtWidgets.QMessageBox(self)
        boite.setWindowTitle(tr("menu.a_propos"))
        logo = Path(__file__).resolve().parent.parent / "logo_128.png"
        if logo.exists():
            boite.setIconPixmap(QtGui.QPixmap(str(logo)))
        code = tr("a_propos.code", code=scelle.code_poste(scelle.publique(self.identite.dh))) if self.identite else ""
        boite.setText(tr("a_propos.texte", version=__version__) + code)
        boite.exec()

    def _basculer_rapports(self, coche: bool):
        try:
            import reporting
            reporting.definir_consentement(bool(coche))
        except Exception:
            pass

    # ------------------------------------------------------------ mise à jour (kit commun)
    def _check_update(self, manual: bool = False):
        if self.en_cours:
            if manual:
                QtWidgets.QMessageBox.information(self, tr("maj.titre"), tr("maj.pas_pendant"))
            return
        if not hasattr(self, "_maj_branche"):
            self._maj_signal.connect(self._update_result)
            self._maj_branche = True
        if manual:
            self.statusBar().showMessage(tr("maj.recherche"))

        def worker():
            try:
                import updater
                info = updater.check(__version__)
                if not info and updater.DERNIERE_ERREUR:
                    info = {"erreur": updater.DERNIERE_ERREUR}
            except Exception as e:
                info = {"erreur": str(e) or type(e).__name__}
            self._maj_signal.emit(info, manual)

        threading.Thread(target=worker, daemon=True, name="ramier-maj").start()

    def _maj_non_verifiee(self, erreur: str):
        """« Impossible de vérifier » n'est pas « à jour » (réseau coupé, certificat refusé…)."""
        import updater
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, tr("maj.titre"),
                                    tr("maj.non_verifiee", version=__version__), parent=self)
        box.setDetailedText(erreur)
        page = box.addButton(tr("maj.page"), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.addButton(tr("maj.plus_tard"), QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is page:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(f"https://github.com/{updater.REPO}/releases/latest"))

    def _update_result(self, info, manual: bool):
        self.statusBar().clearMessage()
        if info and "erreur" in info:
            if manual:
                self._maj_non_verifiee(info["erreur"])
            return
        if not info:
            if manual:
                QtWidgets.QMessageBox.information(self, tr("maj.titre"), tr("maj.a_jour", version=__version__))
            return
        if self.en_cours:
            return
        try:
            import updater
            installe = bool(updater.is_packaged())
            page = f"https://github.com/{updater.REPO}/releases/latest"
        except Exception:
            installe, page = False, ""
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle(tr("maj.titre"))
        box.setText(tr("maj.dispo", nouvelle=info["version"], version=__version__))
        notes = (info.get("notes") or "").strip()
        try:
            import updater
            notes = updater.notes_dans_la_langue(notes, langue())
        except Exception:
            pass
        if notes:
            box.setDetailedText(notes[:4000])
        oui = box.addButton(tr("maj.installer") if installe else tr("maj.page"), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.addButton(tr("maj.plus_tard"), QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not oui:
            return
        if not installe:
            if page:
                QtGui.QDesktopServices.openUrl(QtCore.QUrl(page))
            return
        self._telecharger_maj(info)

    def _telecharger_maj(self, info: dict):
        import updater
        dlg = QtWidgets.QProgressDialog(tr("maj.telechargement"), None, 0, 100, self)
        dlg.setWindowTitle(tr("maj.titre"))
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        etat = {"fait": 0, "total": 0, "fini": False, "erreur": None, "pose": False}

        def _prog(done, total):
            etat["fait"], etat["total"] = done, total

        def worker():
            try:
                etat["pose"] = bool(updater.download_and_apply(info, progress=_prog))
            except Exception as exc:
                etat["erreur"] = exc
            finally:
                etat["fini"] = True

        threading.Thread(target=worker, daemon=True, name="ramier-maj-pose").start()
        poll = QtCore.QTimer(self)
        poll.setInterval(100)

        def tick():
            if not etat["fini"]:
                if etat["total"] > 0:
                    dlg.setValue(min(99, etat["fait"] * 100 // etat["total"]))
                return
            poll.stop()
            dlg.close()
            if etat["erreur"] is not None or not etat["pose"]:
                texte = str(etat["erreur"] or "archive")
                verrou = ("WinError 32" in texte or "used by another process" in texte
                          or isinstance(etat["erreur"], PermissionError))
                QtWidgets.QMessageBox.warning(self, tr("maj.titre"),
                                              tr("maj.verrou") if verrou else tr("maj.echec", erreur=texte))
                return
            QtWidgets.QMessageBox.information(self, tr("maj.titre"), tr("maj.redemarre"))
            self._arreter_moteurs()
            if self.instance:       # sinon la nouvelle version nous réveillerait au lieu de démarrer
                self.instance.fermer()
            try:
                updater.restart()
            finally:
                QtWidgets.QApplication.quit()

        poll.timeout.connect(tick)
        poll.start()
        self._maj_poll = poll

    # ------------------------------------------------------------ rapports
    def _signaler_probleme(self):
        try:
            import reporting
        except Exception:
            return
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(tr("signal.titre"))
        dlg.resize(560, 360)
        lo = QtWidgets.QVBoxLayout(dlg)
        lo.addWidget(QtWidgets.QLabel(tr("signal.invite")))
        texte = QtWidgets.QPlainTextEdit()
        texte.setPlaceholderText(tr("signal.exemple"))
        lo.addWidget(texte)
        note = QtWidgets.QLabel(tr("signal.note"))
        note.setWordWrap(True)
        lo.addWidget(note)
        btns = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                          | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText(tr("signal.envoyer"))
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText(tr("dlg.annuler"))
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lo.addWidget(btns)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        description = texte.toPlainText().strip()
        if not description:
            return
        # état des envois SANS noms de fichiers
        etat = ""
        if self.moteur:
            b = self.moteur.bilan()
            with self.moteur.verrou:
                lignes = [f"{t.taille} o · {t.etat} · {t.erreur} {t.detail[:120]}" for t in self.moteur.taches[:200]]
            etat = f"{b}\nvitesse {self.moteur.vitesse():.0f} o/s · {self.moteur.regul.voulu} envois simultanés\n" + "\n".join(lignes)
        accord = reporting.consentement()
        if accord is not True:
            reporting.definir_consentement(True)
        rapport = reporting.envoyer("manuel", description=description + "\n\n" + etat, version=__version__)
        if accord is not True:
            reporting.definir_consentement(bool(accord))
        chemin = None
        try:
            chemin = reporting.paquet_local(rapport, None)
        except Exception:
            pass
        msg = (tr("signal.parti") if rapport.get("transmis", True) and not chemin else tr("signal.local", chemin=chemin))
        QtWidgets.QMessageBox.information(self, tr("signal.merci"), msg)
