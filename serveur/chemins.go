package main

// Assainissement des chemins envoyés par le client. Le client ne choisit QUE
// le chemin relatif sous le dépôt ; tout ce qui pourrait en sortir (.., chemin
// absolu, lien symbolique planté dans le dépôt) est refusé, et toutes les
// opérations disque passent par os.Root, qui confine au dépôt même en cas de
// lien symbolique.

import (
	"errors"
	"path"
	"strings"
	"unicode/utf8"
)

const (
	dossierEnCours = ".ramier-en-cours" // fichiers partiels, à la racine du dépôt
	maxProfondeur  = 32
	maxComposant   = 255
	maxChemin      = 1024
)

var errChemin = errors.New("chemin refusé")

// caractères interdits sous Windows (le dépôt est lu par SMB depuis Windows)
const interditsWindows = `<>:"/\|?*`

var reservesWindows = map[string]bool{
	"CON": true, "PRN": true, "AUX": true, "NUL": true,
	"COM1": true, "COM2": true, "COM3": true, "COM4": true, "COM5": true, "COM6": true, "COM7": true, "COM8": true, "COM9": true,
	"LPT1": true, "LPT2": true, "LPT3": true, "LPT4": true, "LPT5": true, "LPT6": true, "LPT7": true, "LPT8": true, "LPT9": true,
}

// Fichiers que l'Explorateur interprète en AFFICHANT un dossier, sans clic :
// ils peuvent livrer le mot de passe Windows (NTLM) à un serveur distant.
func fichierPiege(chemin string) bool {
	n := strings.ToLower(path.Base(chemin))
	switch path.Ext(n) {
	case ".lnk", ".url", ".scf", ".pif", ".library-ms", ".searchconnector-ms", ".search-ms", ".theme":
		return true
	}
	return n == "desktop.ini" || n == "autorun.inf"
}

func assainirChemin(brut string) (string, error) {
	if brut == "" || len(brut) > maxChemin || !utf8.ValidString(brut) {
		return "", errChemin
	}
	brut = strings.ReplaceAll(brut, "\\", "/")
	if strings.HasPrefix(brut, "/") {
		return "", errChemin
	}
	parts := strings.Split(brut, "/")
	if len(parts) > maxProfondeur {
		return "", errChemin
	}
	for i, p := range parts {
		if p == "" || p == "." || p == ".." || len(p) > maxComposant {
			return "", errChemin
		}
		if i == 0 && strings.EqualFold(p, dossierEnCours) {
			return "", errChemin
		}
		for _, r := range p {
			// contrôles, et caractères qui inversent l'affichage (« exe.jpg » qui est un .exe)
			if r < 0x20 || r >= 0x7f && r < 0xa0 || r >= 0x202a && r <= 0x202e || r >= 0x2066 && r <= 0x2069 || strings.ContainsRune(interditsWindows, r) {
				return "", errChemin
			}
		}
		if strings.HasSuffix(p, " ") || strings.HasSuffix(p, ".") || strings.HasPrefix(p, " ") {
			return "", errChemin
		}
		base := strings.ToUpper(p)
		if j := strings.IndexByte(base, '.'); j >= 0 {
			base = base[:j]
		}
		if reservesWindows[base] {
			return "", errChemin
		}
	}
	propre := path.Clean(strings.Join(parts, "/"))
	if propre != strings.Join(parts, "/") {
		return "", errChemin
	}
	return propre, nil
}

// variante « nom (2).ext » quand le fichier existe déjà
func variante(chemin string, n int) string {
	dir, base := path.Split(chemin)
	ext := path.Ext(base)
	if ext == base { // « .bashrc » : pas d'extension
		ext = ""
	}
	return dir + strings.TrimSuffix(base, ext) + " (" + itoa(n) + ")" + ext
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var b [20]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	return string(b[i:])
}
