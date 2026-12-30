package main

// Colis : fichier envoyé par un appareil autorisé à expédier, pour UN appareil
// précis. Il est rangé à part (jamais dans le dépôt visible), proposé au seul
// destinataire par les mêmes requêtes que la boîte d'envoi, puis effacé du
// serveur dès que le destinataire en a accusé réception.
//
// Le contenu est chiffré par l'expéditeur pour le seul destinataire : le
// serveur garde des octets qu'il ne peut pas lire, sans même le nom du fichier.
//
// Le colis porte l'identifiant de l'envoi qui l'a apporté : reprendre une
// finalisation interrompue par une coupure retombe sur le même colis.

import (
	"encoding/base64"
	"net/http"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type Colis struct {
	ID      string    `json:"id"`
	De      string    `json:"de"`
	Pour    string    `json:"pour"`
	Taille  int64     `json:"taille"` // chiffré compris
	Morceau int64     `json:"morceau"`
	Env     string    `json:"enveloppe"`
	Cree    time.Time `json:"cree"`
	Recu    time.Time `json:"recu"` // zéro : pas encore récupéré
}

func (c *Colis) fichier() string { return path.Join(dossierEnCours, c.ID+".colis") }

// nom montré aux autres : le libellé de l'invitation, choisi par le
// propriétaire, plutôt que le nom que le poste se donne
func (a *Appareil) nomPublic() string {
	if n := strings.TrimSpace(strings.Map(sansControle, a.Invitation)); n != "" && n != "invitation" {
		return n
	}
	return strings.Map(sansControle, a.Nom)
}

// --- état (appelants : tenir e.mu) ---

func (e *Etat) sauverColis() error {
	return ecrireAtomique(filepath.Join(e.dossier, "colis.json"), e.colis)
}

// colisPret rend le colis si `app` en est le destinataire et qu'il l'attend encore.
func (e *Etat) colisPret(app *Appareil, id string) *Colis {
	c := e.colis[id]
	if c == nil || c.Pour != app.ID || !c.Recu.IsZero() || e.envois[id] != nil {
		return nil // e.envois : finalisation pas encore achevée
	}
	return c
}

func (e *Etat) peutRecevoir(id string) bool {
	a := e.app[id]
	return a != nil && a.Reception && !a.Revoque
}

func (s *Serveur) destinataires(app *Appareil) []map[string]string {
	l := []map[string]string{}
	if !app.Expedition {
		return l
	}
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	for id, a := range s.etat.app {
		if id != app.ID && len(a.Dh) == 32 && s.etat.peutRecevoir(id) {
			l = append(l, map[string]string{"id": id, "nom": a.nomPublic(),
				"cle": base64.StdEncoding.EncodeToString(a.Dh)})
		}
	}
	// deux invitations au même libellé : le nom du poste les départage
	vus := map[string]int{}
	for _, d := range l {
		vus[d["nom"]]++
	}
	for _, d := range l {
		if vus[d["nom"]] > 1 {
			d["nom"] += " (" + s.etat.app[d["id"]].Nom + ", " + d["id"][:4] + ")"
		}
	}
	sort.Slice(l, func(i, j int) bool { return l[i]["nom"]+l[i]["id"] < l[j]["nom"]+l[j]["id"] })
	return l
}

// terminerColis : dernière étape d'un envoi destiné à un appareil (finMu tenu).
func (s *Serveur) terminerColis(w http.ResponseWriter, app *Appareil, e *Envoi) {
	c := &Colis{ID: e.ID, De: app.ID, Pour: e.Pour, Taille: e.Taille, Morceau: e.TailleMorc, Env: e.Enveloppe,
		Cree: time.Now().UTC()}
	s.etat.mu.Lock()
	if !s.etat.peutRecevoir(e.Pour) { // droit retiré pendant l'envoi
		s.etat.mu.Unlock()
		erreur(w, 403, "destinataire")
		return
	}
	s.etat.colis[c.ID] = c
	err := s.etat.sauverColis()
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	if err := s.depot.Rename(path.Join(dossierEnCours, e.ID+".part"), c.fichier()); err != nil {
		if _, err2 := s.depot.Lstat(c.fichier()); err2 != nil { // sinon : renommé juste avant une coupure
			s.journal.Printf("colis %s : %v", c.ID, err)
			erreur(w, 500, "disque")
			return
		}
	}
	if d, err := s.depot.Open(dossierEnCours); err == nil {
		d.Sync()
		d.Close()
	}
	s.etat.mu.Lock()
	s.etat.SupprimerEnvoi(e.ID)
	s.etat.mu.Unlock()
	s.journal.Printf("COLIS %s (%d octets) de %s pour %s", c.ID, c.Taille, app.Nom, c.Pour)
	repondre(w, 200, map[string]any{"ok": true, "colis": c.ID})
}

// listerColis : ce que l'appareil a expédié, et ce qui a été récupéré.
func (s *Serveur) listerColis(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	l := []map[string]any{}
	s.etat.mu.Lock()
	for _, c := range s.etat.colis {
		if c.De == app.ID && s.etat.envois[c.ID] == nil {
			recu := int64(0)
			if !c.Recu.IsZero() {
				recu = c.Recu.Unix()
			}
			l = append(l, map[string]any{"id": c.ID, "pour": c.Pour, "recu": recu})
		}
	}
	s.etat.mu.Unlock()
	repondre(w, 200, map[string]any{"colis": l})
}

// annulerColis : l'expéditeur reprend un colis pas encore récupéré.
func (s *Serveur) annulerColis(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	s.etat.mu.Lock()
	c := s.etat.colis[r.PathValue("id")]
	if c == nil || c.De != app.ID || !c.Recu.IsZero() || s.etat.envois[c.ID] != nil {
		s.etat.mu.Unlock()
		erreur(w, 404, "colis_inconnu")
		return
	}
	delete(s.etat.colis, c.ID)
	err := s.etat.sauverColis()
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	s.depot.Remove(c.fichier())
	s.journal.Printf("colis %s repris par %s", c.ID, app.Nom)
	repondre(w, 200, map[string]any{"ok": true})
}

// accuserColis : reçu et vérifié chez le destinataire, la copie du serveur est effacée.
func (s *Serveur) accuserColis(w http.ResponseWriter, app *Appareil, c *Colis) {
	s.etat.mu.Lock()
	if !c.Recu.IsZero() || s.etat.colis[c.ID] != c {
		s.etat.mu.Unlock()
		repondre(w, 200, map[string]any{"ok": true})
		return
	}
	c.Recu = time.Now().UTC()
	err := s.etat.sauverColis()
	if err != nil {
		c.Recu = time.Time{}
	}
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	s.depot.Remove(c.fichier())
	s.journal.Printf("RÉCUPÉRÉ %s (%d octets) par %s, colis effacé du serveur", c.ID, c.Taille, app.Nom)
	s.etat.mu.Lock()
	de := "?"
	if a := s.etat.app[c.De]; a != nil {
		de = a.nomPublic()
	}
	s.etat.mu.Unlock()
	s.noterAccuse(fichierBoite{Chemin: "(fichier chiffré envoyé par " + de + ")", Taille: c.Taille}, app)
	repondre(w, 200, map[string]any{"ok": true})
}

// ménage : traces des colis récupérés depuis plus de 30 jours ; rend les fichiers à garder
func (s *Serveur) menageColis() map[string]bool {
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	garder, change := map[string]bool{}, false
	for id, c := range s.etat.colis {
		if c.Recu.IsZero() {
			garder[id+".colis"] = true
		} else if time.Since(c.Recu) > 30*24*time.Hour {
			delete(s.etat.colis, id)
			change = true
		}
	}
	if change {
		s.etat.sauverColis()
	}
	return garder
}
