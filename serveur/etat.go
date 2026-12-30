package main

// État persistant : appareils appairés, invitations, envois en cours.
// Petits fichiers JSON écrits de façon atomique (fichier temporaire + fsync +
// renommage + fsync du dossier) : une coupure de courant laisse toujours
// l'ancienne ou la nouvelle version, jamais un fichier tronqué.

import (
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

type Appareil struct {
	ID         string    `json:"id"`
	Nom        string    `json:"nom"`
	Cle        []byte    `json:"cle"` // clé publique Ed25519 (32 octets)
	Dh         []byte    `json:"dh"`  // clé publique X25519 : fichiers chiffrés pour lui seul
	Cree       time.Time `json:"cree"`
	VuLe       time.Time `json:"vu_le"`
	Revoque    bool      `json:"revoque"`
	Invitation string    `json:"invitation"` // libellé de l'invitation utilisée
	Reception  bool      `json:"reception"`  // peut recevoir ce que d\'autres appareils lui envoient
	Boite      bool      `json:"boite"`      // reçoit en plus les fichiers du dossier « boîte d\'envoi »
	Expedition bool      `json:"expedition"` // peut envoyer un fichier à un autre appareil
}

type Invitation struct {
	Empreinte  string    `json:"empreinte"` // sha256 du code, jamais le code en clair
	Libelle    string    `json:"libelle"`
	Expire     time.Time `json:"expire"`
	Utilisee   bool      `json:"utilisee"`
	Reception  bool      `json:"reception"`
	Boite      bool      `json:"boite"`
	Expedition bool      `json:"expedition"`
}

type Envoi struct {
	ID         string    `json:"id"`
	Appareil   string    `json:"appareil"`
	Chemin     string    `json:"chemin"` // relatif au dépôt, déjà assaini
	Taille     int64     `json:"taille"`
	TailleMorc int64     `json:"taille_morceau"`
	NbMorceaux int       `json:"nb_morceaux"`
	Empreintes []string  `json:"empreintes"` // sha256 hex de chaque morceau reçu ("" = manquant)
	Pour       string    `json:"pour"`       // appareil destinataire, "" = le dépôt
	Enveloppe  string    `json:"enveloppe"`  // nom, taille, clé du fichier : lisibles du seul destinataire
	Modifie    int64     `json:"modifie"`    // date de modification d'origine (unix), 0 = inconnue
	Cree       time.Time `json:"cree"`
	Maj        time.Time `json:"maj"`
}

func (e *Envoi) Manquants() []int {
	m := []int{}
	for i, h := range e.Empreintes {
		if h == "" {
			m = append(m, i)
		}
	}
	return m
}

func (e *Envoi) LongueurMorceau(n int) int64 {
	if n == e.NbMorceaux-1 {
		return e.Taille - int64(n)*e.TailleMorc
	}
	return e.TailleMorc
}

type Etat struct {
	dossier string
	mu      sync.Mutex
	app     map[string]*Appareil
	inv     map[string]*Invitation
	envois  map[string]*Envoi
	colis   map[string]*Colis
	accuses map[string]map[string]accuse // appareil → id de fichier → accusé
}

func ecrireAtomique(chemin string, v any) error {
	data, err := json.MarshalIndent(v, "", " ")
	if err != nil {
		return err
	}
	tmp := chemin + ".tmp"
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if e2 := f.Close(); err == nil {
		err = e2
	}
	if err != nil {
		os.Remove(tmp)
		return err
	}
	if err := os.Rename(tmp, chemin); err != nil {
		return err
	}
	if d, err := os.Open(filepath.Dir(chemin)); err == nil {
		d.Sync()
		d.Close()
	}
	return nil
}

func lireJSON(chemin string, v any) error {
	data, err := os.ReadFile(chemin)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return json.Unmarshal(data, v)
}

func ouvrirEtat(dossier string) (*Etat, error) {
	if err := os.MkdirAll(filepath.Join(dossier, "envois"), 0o700); err != nil {
		return nil, err
	}
	e := &Etat{dossier: dossier, app: map[string]*Appareil{}, inv: map[string]*Invitation{}, envois: map[string]*Envoi{},
		accuses: map[string]map[string]accuse{}, colis: map[string]*Colis{}}
	if err := lireJSON(filepath.Join(dossier, "appareils.json"), &e.app); err != nil {
		return nil, fmt.Errorf("appareils.json : %w", err)
	}
	if err := lireJSON(filepath.Join(dossier, "invitations.json"), &e.inv); err != nil {
		return nil, fmt.Errorf("invitations.json : %w", err)
	}
	if err := lireJSON(filepath.Join(dossier, "accuses.json"), &e.accuses); err != nil {
		return nil, fmt.Errorf("accuses.json : %w", err)
	}
	if err := lireJSON(filepath.Join(dossier, "colis.json"), &e.colis); err != nil {
		return nil, fmt.Errorf("colis.json : %w", err)
	}
	liste, err := os.ReadDir(filepath.Join(dossier, "envois"))
	if err != nil {
		return nil, err
	}
	for _, d := range liste {
		if filepath.Ext(d.Name()) != ".json" {
			continue
		}
		id := strings.TrimSuffix(d.Name(), ".json")
		env, err := e.chargerEnvoi(id)
		if err != nil {
			return nil, fmt.Errorf("envoi %s : %w", id, err)
		}
		e.envois[id] = env
	}
	return e, nil
}

// --- appareils et invitations (appelants : tenir e.mu) ---

func (e *Etat) sauverAppareils() error {
	return ecrireAtomique(filepath.Join(e.dossier, "appareils.json"), e.app)
}

func (e *Etat) sauverInvitations() error {
	return ecrireAtomique(filepath.Join(e.dossier, "invitations.json"), e.inv)
}

func (e *Etat) Appareil(id string) (*Appareil, ed25519.PublicKey) {
	e.mu.Lock()
	defer e.mu.Unlock()
	a := e.app[id]
	if a == nil || a.Revoque || len(a.Cle) != ed25519.PublicKeySize {
		return nil, nil
	}
	cp := *a
	return &cp, ed25519.PublicKey(cp.Cle)
}

func (e *Etat) Vu(id string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if a := e.app[id]; a != nil && time.Since(a.VuLe) > time.Hour {
		a.VuLe = time.Now().UTC()
		e.sauverAppareils()
	}
}

func (e *Etat) ListeAppareils() []Appareil {
	e.mu.Lock()
	defer e.mu.Unlock()
	l := []Appareil{}
	for _, a := range e.app {
		l = append(l, *a)
	}
	sort.Slice(l, func(i, j int) bool { return l[i].Cree.Before(l[j].Cree) })
	return l
}

// --- envois ---
// Un envoi = <id>.json (description, écrite une fois) + <id>.journal (une ligne
// « n empreinte » par morceau reçu, ajoutée puis fsync). Écrire tout l'état à
// chaque morceau coûterait O(n²) sur un fichier de plusieurs To.

type envoiDisque struct {
	ID         string    `json:"id"`
	Appareil   string    `json:"appareil"`
	Chemin     string    `json:"chemin"`
	Taille     int64     `json:"taille"`
	TailleMorc int64     `json:"taille_morceau"`
	NbMorceaux int       `json:"nb_morceaux"`
	Modifie    int64     `json:"modifie"`
	Cree       time.Time `json:"cree"`
	Pour       string    `json:"pour,omitempty"`
	Enveloppe  string    `json:"enveloppe,omitempty"`
}

func (e *Etat) cheminEnvoi(id, ext string) string {
	return filepath.Join(e.dossier, "envois", id+ext)
}

func (e *Etat) CreerEnvoi(env *Envoi) error {
	d := envoiDisque{env.ID, env.Appareil, env.Chemin, env.Taille, env.TailleMorc, env.NbMorceaux, env.Modifie, env.Cree, env.Pour, env.Enveloppe}
	if err := ecrireAtomique(e.cheminEnvoi(env.ID, ".json"), d); err != nil {
		return err
	}
	e.envois[env.ID] = env
	return nil
}

// MarquerMorceau ajoute le morceau au journal (fsync) puis à l'état mémoire.
func (e *Etat) MarquerMorceau(env *Envoi, n int, empreinte string) error {
	f, err := os.OpenFile(e.cheminEnvoi(env.ID, ".journal"), os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	_, err = fmt.Fprintf(f, "%d %s\n", n, empreinte)
	if err == nil {
		err = f.Sync()
	}
	if e2 := f.Close(); err == nil {
		err = e2
	}
	if err != nil {
		return err
	}
	env.Empreintes[n] = empreinte
	env.Maj = time.Now().UTC()
	return nil
}

func (e *Etat) chargerEnvoi(id string) (*Envoi, error) {
	var d envoiDisque
	if err := lireJSON(e.cheminEnvoi(id, ".json"), &d); err != nil {
		return nil, err
	}
	if d.ID != id || d.NbMorceaux < 0 || d.NbMorceaux > maxMorceaux {
		return nil, fmt.Errorf("description invalide")
	}
	env := &Envoi{ID: d.ID, Appareil: d.Appareil, Chemin: d.Chemin, Taille: d.Taille, TailleMorc: d.TailleMorc,
		NbMorceaux: d.NbMorceaux, Empreintes: make([]string, d.NbMorceaux), Pour: d.Pour, Enveloppe: d.Enveloppe, Modifie: d.Modifie, Cree: d.Cree, Maj: d.Cree}
	if st, err := os.Stat(e.cheminEnvoi(id, ".journal")); err == nil {
		env.Maj = st.ModTime().UTC()
	}
	data, err := os.ReadFile(e.cheminEnvoi(id, ".journal"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	for _, ligne := range strings.Split(string(data), "\n") {
		var n int
		var h string
		// une dernière ligne tronquée par une coupure est simplement ignorée :
		// le morceau sera renvoyé
		if c, _ := fmt.Sscanf(ligne, "%d %64s", &n, &h); c == 2 && len(h) == 64 && n >= 0 && n < env.NbMorceaux {
			env.Empreintes[n] = h
		}
	}
	return env, nil
}

func (e *Etat) SupprimerEnvoi(id string) {
	delete(e.envois, id)
	os.Remove(e.cheminEnvoi(id, ".journal"))
	os.Remove(e.cheminEnvoi(id, ".json"))
}
