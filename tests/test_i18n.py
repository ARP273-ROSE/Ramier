"""Garde-fous de traduction."""
import re
import string
import subprocess
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from ramier import i18n  # noqa: E402


def champs(modele: str) -> set:
    return {nom for _, nom, _, _ in string.Formatter().parse(modele) if nom}


def test_toutes_les_cles_dans_les_deux_langues():
    for cle, textes in i18n.TEXTES.items():
        for lg in i18n.LANGUES:
            assert textes.get(lg, "").strip(), f"{cle} : texte {lg} vide ou absent"


def test_memes_champs_de_format():
    for cle, textes in i18n.TEXTES.items():
        assert champs(textes["fr"]) == champs(textes["en"]), cle


def test_chaque_cle_citee_est_traduite():
    """Toute clé écrite dans le code (tr("x.y"), erreurs du moteur) a un texte."""
    manquantes = set()
    for f in [RACINE / "run.py", *(RACINE / "ramier").glob("*.py")]:
        texte = f.read_text(encoding="utf-8")
        for cle in re.findall(r'tr\(\s*["\']([a-z_]+\.[a-z_.]+)["\']', texte):
            if cle not in i18n.TEXTES:
                manquantes.add(cle)
        for cle in re.findall(r'["\']((?:err|bloque|etat|duree)\.[a-z_]+)["\']', texte):
            if cle not in i18n.TEXTES:
                manquantes.add(cle)
    from ramier import moteur
    for etat in (moteur.ATTENTE, moteur.PREPARATION, moteur.ENVOI, moteur.FINALISATION,
                 moteur.TERMINE, moteur.ERREUR, moteur.ANNULE):
        if f"etat.{etat}" not in i18n.TEXTES:
            manquantes.add(etat)
    assert not manquantes, manquantes


def test_cle_inconnue_ne_casse_rien():
    assert i18n.tr("cle.qui.n.existe.pas") == "cle.qui.n.existe.pas"


def test_tailles_et_durees():
    i18n.definir_langue("fr")
    assert i18n.octets(1_500_000_000) == "1,5 Go" and i18n.octets(0) == "0 o"
    assert i18n.duree(3725) == "1 h 02 min"
    i18n.definir_langue("en")
    assert i18n.octets(1_500_000_000) == "1.5 GB"
    assert i18n.duree(90) == "1 min 30 s"


def test_detection_par_environnement(monkeypatch):
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert i18n.detecter() == "fr"
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert i18n.detecter() == "en"


def test_option_version():
    sortie = subprocess.run([sys.executable, str(RACINE / "run.py"), "--version"],
                            capture_output=True, text=True, timeout=60)
    assert sortie.returncode == 0 and sortie.stdout.startswith("Ramier ")
