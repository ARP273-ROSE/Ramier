#!/usr/bin/env python3
"""Lanceur de Ramier — envoyer des fichiers de toute taille vers le serveur de dépôt.

    python run.py              ouvre la fenêtre
    python run.py --check      vérifie que tout se charge (construction des paquets)

Branchement du kit commun : rapports d'incident (plantage Python, crash natif,
gel), accord au premier lancement, verrou nommé lu par l'installeur,
vérification silencieuse des mises à jour.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) or ".")

NOM = "Ramier"
_fichier_faulthandler = None


def _dossier_donnees() -> Path:
    """Données hors du dossier d'installation : elles survivent aux mises à jour.

    Windows : %LOCALAPPDATA%\\Ramier ; macOS : ~/Library/Application Support/Ramier ;
    Linux : $XDG_STATE_HOME/Ramier (~/.local/state/Ramier). Depuis les sources :
    le dossier du dépôt.
    """
    if os.environ.get("RAMIER_DONNEES"):
        base = Path(os.environ["RAMIER_DONNEES"])
        base.mkdir(parents=True, exist_ok=True)
        return base
    ici = Path(__file__).resolve().parent
    python = ici.parent / "python"
    installe = (python / "python.exe").exists() or (python / "bin" / "python3").exists()
    if not installe:
        base = ici
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / NOM
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / NOM
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / NOM
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path.home()
    return base


def _demarrer_rapports() -> None:
    dossier = _dossier_donnees()
    trace_native = dossier / "_crash_natif.log"
    # La trace de la session précédente est relevée AVANT de rouvrir le
    # fichier : l'ouverture en écriture le vide.
    try:
        import reporting
        from ramier import __version__
        reporting.init(dossier, application="ramier", version=__version__)
        reporting.relever_crash_natif(trace_native)
        reporting.reprendre_file_en_fond()
    except Exception:
        pass
    try:
        import faulthandler
        global _fichier_faulthandler
        _fichier_faulthandler = open(trace_native, "w", encoding="utf-8")
        faulthandler.enable(file=_fichier_faulthandler, all_threads=True)
    except Exception:
        pass


def _demander_accord(win) -> None:
    try:
        import reporting
        from PyQt6 import QtWidgets
        premier = reporting.consentement() is None
        if premier:
            boite = QtWidgets.QMessageBox(win)
            boite.setWindowTitle(NOM)
            boite.setIcon(QtWidgets.QMessageBox.Icon.Question)
            from ramier.i18n import tr
            boite.setText(tr("accord.titre"))
            boite.setInformativeText(tr("accord.texte"))
            oui = boite.addButton(tr("dlg.oui"), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            boite.addButton(tr("dlg.non"), QtWidgets.QMessageBox.ButtonRole.RejectRole)
            boite.exec()
            reporting.definir_consentement(boite.clickedButton() is oui)
            win.act_autoreport.setChecked(reporting.consentement() is True)
        reporting.signaler_demarrage(premier=premier)
    except Exception:
        pass


def _rapport_crash(exc: BaseException) -> None:
    """Une application fenêtrée n'a pas de console : sans ce filet, une erreur
    au démarrage fermerait le programme sans rien montrer."""
    import datetime
    import traceback
    texte = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    entete = f"{NOM} — erreur au démarrage — {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n"
    chemin = _dossier_donnees() / "ramier-erreur.log"
    try:
        with open(chemin, "a", encoding="utf-8") as fh:
            fh.write(entete + texte + "\n")
    except OSError:
        chemin = "(journal impossible à écrire)"
    sys.stderr.write(entete + texte)
    try:
        import reporting
        reporting.signaler_plantage(texte)
    except Exception:
        pass
    try:
        from PyQt6 import QtWidgets
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        from ramier.i18n import tr
        QtWidgets.QMessageBox.critical(
            None, NOM, tr("demarrage.echec", erreur=f"{type(exc).__name__}: {exc}", chemin=chemin))
    except Exception:
        pass


def _verifier() -> int:
    """--check : l'application et ses dépendances se chargent (lancé par la
    construction des paquets avec l'interpréteur embarqué ; aucune fenêtre)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PyQt6 import QtWidgets
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
        import interface_kit  # noqa: F401
        import reporting  # noqa: F401
        import updater  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        Ed25519PrivateKey.generate().sign(b"essai")
        from ramier import fenetre, identite, moteur, protocole, style  # noqa: F401
        style.appliquer(app)
        del app
    except Exception as exc:
        print(f"Ramier : ECHEC / FAILED -- {type(exc).__name__}: {exc}")
        return 1
    print("Ramier : OK")
    return 0


def main() -> int:
    if "--check" in sys.argv[1:]:
        return _verifier()
    from ramier.i18n import definir_langue, tr
    ap = argparse.ArgumentParser(description=tr("cli.description"))
    ap.add_argument("--lang", choices=["fr", "en"], help="interface language / langue")
    from ramier import __version__
    ap.add_argument("--version", action="version", version=f"Ramier {__version__}")
    ap.add_argument("--discret", action="store_true",
                    help="start near the clock, no window / démarrer près de l'horloge, sans fenêtre")
    ap.add_argument("fichiers", nargs="*", help="files or folders to send / fichiers ou dossiers à envoyer")
    args = ap.parse_args()
    definir_langue(args.lang)

    _demarrer_rapports()
    from PyQt6 import QtCore, QtGui, QtWidgets
    from ramier.arriere_plan import InstanceUnique
    from ramier.fenetre import FenetrePrincipale

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(NOM)
    instance = InstanceUnique(_dossier_donnees())
    if instance.deja_lancee(args.fichiers):     # l'autre fenêtre se montre et prend les fichiers
        return 0
    instance.ecouter()
    if not args.lang:
        choix = QtCore.QSettings("ARP273-ROSE", NOM).value("langue", "auto", type=str)
        definir_langue(choix if choix in ("fr", "en") else None)
    from ramier import style
    style.appliquer(app)            # apparence figée, indépendante du thème du système
    try:
        import interface_kit
        interface_kit.installer_dialogues_fichiers()
    except Exception:
        pass
    # Verrou nommé lu par l'installeur Inno (AppMutex = <nom_fichier>EnCours).
    if sys.platform == "win32":
        try:
            import ctypes
            app._mutex_installeur = ctypes.windll.kernel32.CreateMutexW(None, False, f"{NOM}EnCours")
        except Exception:
            pass
    icone = Path(__file__).resolve().parent / "logo.png"
    if icone.exists():
        app.setWindowIcon(QtGui.QIcon(str(icone)))

    win = FenetrePrincipale(_dossier_donnees())
    win.instance = instance
    instance.demande.connect(win.montrer)
    # sans icône près de l'horloge ou sans accès, une fenêtre cachée serait introuvable
    discret = args.discret and win.plateau is not None and win.identite is not None
    if not discret:
        win.show()
    if win.identite is None:
        QtCore.QTimer.singleShot(300, win.demander_invitation)
    if args.fichiers:
        QtCore.QTimer.singleShot(500, lambda: win.ajouter(args.fichiers))

    if not discret:                 # aucune question à l'ouverture de session
        QtCore.QTimer.singleShot(1200, lambda: _demander_accord(win))
    try:
        import updater
        if updater.is_packaged():
            QtCore.QTimer.singleShot(3000, lambda: win._check_update(manual=False))
    except Exception:
        pass
    try:
        import reporting
        vigie = reporting.Vigie(seuil=10.0, periode=2.0)
        vigie.demarrer()
        minuteur = QtCore.QTimer(win)
        minuteur.timeout.connect(vigie.battre)
        minuteur.start(2000)
        win._vigie, win._vigie_timer = vigie, minuteur
    except Exception:
        pass
    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as _exc:          # noqa: BLE001 — filet volontaire
        _rapport_crash(_exc)
        sys.exit(1)
