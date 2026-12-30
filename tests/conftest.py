"""Les essais écrivent dans des dossiers jetables, jamais dans le profil."""
import os
import tempfile

os.environ.setdefault("RAMIER_DONNEES", tempfile.mkdtemp(prefix="ramier-essais-"))
