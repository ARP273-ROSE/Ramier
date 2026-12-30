package main

// Boîte d'envoi : dossier du serveur dont les fichiers sont proposés aux
// appareils autorisés à recevoir. C'est toujours le poste qui vient chercher
// (rien ne s'ouvre chez lui). Le dossier est monté en LECTURE SEULE : le
// service ne peut ni modifier ni effacer ce qui s'y trouve ; les accusés de
// réception vont dans l'état.
//
// Les postes interrogent la boîte chaque minute, mais le disque n'est relu que
// si le noyau (inotify) a signalé un changement : un disque en veille y reste.

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	morceauBoite   = 8 << 20          // 8 Mio : tient en mémoire, plusieurs à la fois
	lecturesBoite  = 8                // morceaux lus en même temps, tous postes confondus
	reposBoite     = 20 * time.Second // un fichier touché plus récemment est peut-être encore en cours de copie
	relectureBoite = 10 * time.Minute // seulement si inotify est indisponible
	journalAccuses = "Fichiers récupérés.txt"
)

type fichierBoite struct {
	ID      string `json:"id"`
	Chemin  string `json:"chemin"`
	Taille  int64  `json:"taille"`
	Modifie int64  `json:"modifie"`
	ns      int64
}

type accuse struct {
	Chemin string    `json:"chemin"`
	Taille int64     `json:"taille"`
	Quand  time.Time `json:"quand"`
}

// communs à la boîte et aux colis
var (
	placesBoite  = make(chan struct{}, lecturesBoite)
	tamponsBoite = sync.Pool{New: func() any { t := make([]byte, morceauBoite); return &t }}
)

type Boite struct {
	chemin  string
	racine  *os.Root
	journal *log.Logger
	repos   time.Duration

	mu       sync.Mutex
	liste    []fichierBoite
	parID    map[string]fichierBoite
	aRelire  bool
	relireLe time.Time // fichier trop récent : relire à partir de ce moment
	lu       time.Time
	inotify  int // -1 : indisponible
	refuses  map[string]bool
}

func ouvrirBoite(chemin string, journal *log.Logger) (*Boite, error) {
	racine, err := os.OpenRoot(chemin)
	if err != nil {
		return nil, err
	}
	b := &Boite{chemin: chemin, racine: racine, journal: journal, repos: reposBoite, aRelire: true,
		parID: map[string]fichierBoite{}, refuses: map[string]bool{}}
	b.inotify, err = syscall.InotifyInit1(syscall.IN_CLOEXEC)
	if err != nil {
		journal.Printf("boîte d'envoi : inotify indisponible (%v), relecture toutes les %s", err, relectureBoite)
		b.inotify = -1
	} else {
		go b.ecouter()
	}
	return b, nil
}

func (b *Boite) ecouter() {
	tampon := make([]byte, 64<<10)
	for {
		n, err := syscall.Read(b.inotify, tampon)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		b.mu.Lock()
		b.aRelire = true
		if err != nil || n <= 0 {
			b.inotify = -1
			b.mu.Unlock()
			return
		}
		b.mu.Unlock()
	}
}

// fichiers de service de Windows, macOS et des logiciels : jamais envoyés
func ignorer(nom string) bool {
	n := strings.ToLower(nom)
	return strings.HasPrefix(n, ".") || strings.HasPrefix(n, "~$") || n == "thumbs.db" || n == "desktop.ini" ||
		strings.HasSuffix(n, ".tmp") || strings.HasSuffix(n, ".part") || strings.HasSuffix(n, ".crdownload")
}

func idBoite(chemin string, taille, ns int64) string {
	h := sha256.Sum256(fmt.Appendf(nil, "%s\x00%d\x00%d", chemin, taille, ns))
	return hex.EncodeToString(h[:16])
}

// Lister rend les fichiers prêts ; ne touche au disque que si quelque chose a changé.
func (b *Boite) Lister() []fichierBoite {
	b.mu.Lock()
	defer b.mu.Unlock()
	now := time.Now()
	if !(b.aRelire || !b.relireLe.IsZero() && now.After(b.relireLe) ||
		b.inotify < 0 && now.Sub(b.lu) > relectureBoite) {
		return b.liste
	}
	b.aRelire, b.relireLe, b.lu = false, time.Time{}, now
	liste := []fichierBoite{}
	const masque = syscall.IN_CREATE | syscall.IN_MODIFY | syscall.IN_CLOSE_WRITE | syscall.IN_DELETE |
		syscall.IN_MOVED_FROM | syscall.IN_MOVED_TO | syscall.IN_ATTRIB | syscall.IN_ONLYDIR
	err := fs.WalkDir(b.racine.FS(), ".", func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			if p == "." {
				return err
			}
			b.aRelire = true // disparu pendant la lecture
			return nil
		}
		if p != "." && ignorer(d.Name()) {
			if d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			// surveiller AVANT de lister : rien ne peut arriver entre les deux sans être vu
			if b.inotify >= 0 {
				if _, err := syscall.InotifyAddWatch(b.inotify, filepath.Join(b.chemin, p), masque); err != nil {
					b.journal.Printf("boîte d'envoi : surveillance de %s : %v", p, err)
				}
			}
			return nil
		}
		if !d.Type().IsRegular() { // liens symboliques, tubes… : jamais suivis
			return nil
		}
		st, err := d.Info()
		if err != nil {
			b.aRelire = true
			return nil
		}
		if propre, err := assainirChemin(p); err != nil || propre != p {
			if !b.refuses[p] {
				b.refuses[p] = true
				b.journal.Printf("boîte d'envoi : nom impossible sous Windows, ignoré : %q", p)
			}
			return nil
		}
		touche := st.ModTime()
		if s, ok := st.Sys().(*syscall.Stat_t); ok {
			touche = time.Unix(s.Ctim.Unix())
		}
		if age := now.Sub(touche); age >= 0 && age < b.repos {
			if fin := touche.Add(b.repos); b.relireLe.IsZero() || fin.Before(b.relireLe) {
				b.relireLe = fin
			}
			return nil
		}
		ns := st.ModTime().UnixNano()
		liste = append(liste, fichierBoite{ID: idBoite(p, st.Size(), ns), Chemin: p, Taille: st.Size(),
			Modifie: st.ModTime().Unix(), ns: ns})
		return nil
	})
	if err != nil {
		b.journal.Printf("boîte d'envoi illisible : %v", err)
		b.aRelire = true
		return b.liste
	}
	b.liste, b.parID = liste, map[string]fichierBoite{}
	for _, f := range liste {
		b.parID[f.ID] = f
	}
	return liste
}

func (b *Boite) trouver(id string) (fichierBoite, bool) {
	if b == nil {
		return fichierBoite{}, false
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	f, ok := b.parID[id]
	return f, ok
}

// ---------- accusés de réception (appelants : tenir e.mu) ----------

func (e *Etat) sauverAccuses() error {
	return ecrireAtomique(filepath.Join(e.dossier, "accuses.json"), e.accuses)
}

// ---------- requêtes ----------

var empreinteVide = hexVide()

func hexVide() string { h := sha256.Sum256(nil); return hex.EncodeToString(h[:]) }

// receveur authentifie et vérifie que l'appareil a le droit de recevoir.
func (s *Serveur) receveur(w http.ResponseWriter, r *http.Request, contenu string) (*Appareil, bool) {
	app, ok := s.authentifier(w, r, contenu)
	if !ok {
		return nil, false
	}
	if !app.Reception {
		erreur(w, 404, "reception_non_autorisee")
		return nil, false
	}
	return app, true
}

func (s *Serveur) listerBoite(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	reste := []fichierBoite{}
	recoit := app.Reception
	if recoit {
		var tous []fichierBoite
		if s.boite != nil {
			tous = s.boite.Lister()
		}
		s.etat.mu.Lock()
		for id, c := range s.etat.colis {
			if s.etat.colisPret(app, id) != nil {
				reste = append(reste, fichierBoite{ID: id, Chemin: c.Chemin, Taille: c.Taille, Modifie: c.Modifie})
			}
		}
		for _, f := range tous {
			if _, deja := s.etat.accuses[app.ID][f.ID]; !deja {
				reste = append(reste, f)
			}
		}
		s.etat.mu.Unlock()
	}
	repondre(w, 200, map[string]any{"recoit": recoit, "morceau": morceauBoite, "fichiers": reste})
}

func (s *Serveur) envoyerMorceau(w http.ResponseWriter, r *http.Request) {
	app, ok := s.receveur(w, r, empreinteVide)
	if !ok {
		return
	}
	id := r.PathValue("id")
	var racine *os.Root
	var fichier string
	f, ok := s.boite.trouver(id)
	if ok {
		racine, fichier = s.boite.racine, f.Chemin
	} else {
		s.etat.mu.Lock()
		if c := s.etat.colisPret(app, id); c != nil {
			racine, fichier, ok = s.depot, c.fichier(), true
			f = fichierBoite{ID: id, Chemin: c.Chemin, Taille: c.Taille}
		}
		s.etat.mu.Unlock()
	}
	if !ok {
		erreur(w, 404, "fichier_inconnu")
		return
	}
	n, err := strconv.ParseInt(r.PathValue("n"), 10, 64)
	if err != nil || n < 0 || n >= (f.Taille+morceauBoite-1)/morceauBoite {
		erreur(w, 400, "morceau")
		return
	}
	select {
	case placesBoite <- struct{}{}:
		defer func() { <-placesBoite }()
	case <-r.Context().Done():
		return
	}
	debut := n * morceauBoite
	tampon := tamponsBoite.Get().(*[]byte)
	defer tamponsBoite.Put(tampon)
	data := (*tampon)[:min(morceauBoite, f.Taille-debut)]
	fic, err := racine.Open(fichier)
	if err != nil {
		erreur(w, 410, "fichier_change")
		return
	}
	defer fic.Close()
	_, err = io.ReadFull(io.NewSectionReader(fic, debut, int64(len(data))), data)
	// contrôlé APRÈS la lecture : les octets lus sont bien ceux de la version annoncée
	st, err2 := fic.Stat()
	if err2 != nil || !st.Mode().IsRegular() || st.Size() != f.Taille || f.ns != 0 && st.ModTime().UnixNano() != f.ns {
		erreur(w, 410, "fichier_change")
		return
	}
	if err != nil {
		s.journal.Printf("boîte d'envoi : lecture de %s : %v", f.Chemin, err)
		erreur(w, 500, "disque")
		return
	}
	h := sha256.Sum256(data)
	http.NewResponseController(w).SetWriteDeadline(time.Now().Add(15 * time.Minute))
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Cache-Control", "no-store, no-transform")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("X-Ramier-Contenu", hex.EncodeToString(h[:]))
	w.Write(data)
	http.NewResponseController(w).SetWriteDeadline(time.Time{})
}

func (s *Serveur) accuser(w http.ResponseWriter, r *http.Request) {
	_, h, ok := lireCorps(w, r)
	if !ok {
		return
	}
	app, ok := s.receveur(w, r, h)
	if !ok {
		return
	}
	f, ok := s.boite.trouver(r.PathValue("id"))
	if !ok {
		s.etat.mu.Lock()
		c := s.etat.colisPret(app, r.PathValue("id"))
		s.etat.mu.Unlock()
		if c != nil {
			s.accuserColis(w, app, c)
			return
		}
	}
	if !ok { // retiré de la boîte entre-temps : rien à retenir
		repondre(w, 200, map[string]any{"ok": true})
		return
	}
	s.etat.mu.Lock()
	_, deja := s.etat.accuses[app.ID][f.ID]
	var err error
	if !deja {
		if s.etat.accuses[app.ID] == nil {
			s.etat.accuses[app.ID] = map[string]accuse{}
		}
		s.etat.accuses[app.ID][f.ID] = accuse{f.Chemin, f.Taille, time.Now().UTC()}
		err = s.etat.sauverAccuses()
	}
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	if !deja {
		s.journal.Printf("RÉCUPÉRÉ %s (%d octets) par %s", f.Chemin, f.Taille, app.Nom)
		s.noterAccuse(f, app)
	}
	repondre(w, 200, map[string]any{"ok": true})
}

// une ligne lisible dans le dépôt, pour qui n'a pas la ligne de commande
func (s *Serveur) noterAccuse(f fichierBoite, app *Appareil) {
	s.finMu.Lock()
	defer s.finMu.Unlock()
	fic, err := s.depot.OpenFile(journalAccuses, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o664)
	if err != nil {
		s.journal.Printf("%s : %v", journalAccuses, err)
		return
	}
	defer fic.Close()
	fmt.Fprintf(fic, "%s  %s  (%d octets)  par %s\r\n", time.Now().Format("2006-01-02 15:04"),
		path.Clean(f.Chemin), f.Taille, strings.Map(sansControle, app.Nom))
}

func sansControle(r rune) rune {
	if r < 0x20 || r == 0x7f {
		return -1
	}
	return r
}

// ménage : accusés de fichiers retirés de la boîte depuis plus de 30 jours
func (s *Serveur) menageAccuses() {
	if s.boite == nil {
		return
	}
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	change := false
	for _, m := range s.etat.accuses {
		for id, a := range m {
			if _, la := s.boite.trouver(id); !la && time.Since(a.Quand) > 30*24*time.Hour {
				delete(m, id)
				change = true
			}
		}
	}
	if change {
		s.etat.sauverAccuses()
	}
}

func (s *Serveur) autoriserReception(id string, oui bool) error {
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	a := s.etat.app[id]
	if a == nil {
		return fmt.Errorf("appareil inconnu")
	}
	a.Reception = oui
	return s.etat.sauverAppareils()
}

func (s *Serveur) autoriserExpedition(id string, oui bool) error {
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	a := s.etat.app[id]
	if a == nil {
		return fmt.Errorf("appareil inconnu")
	}
	a.Expedition = oui
	return s.etat.sauverAppareils()
}

// état de la boîte et des colis pour l'administration
func (s *Serveur) vueBoite() []map[string]string {
	l := []map[string]string{}
	var tous []fichierBoite
	if s.boite != nil {
		tous = s.boite.Lister()
	}
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	for _, f := range tous {
		for _, a := range s.etat.app {
			if !a.Reception || a.Revoque {
				continue
			}
			etat := "en attente"
			if x, ok := s.etat.accuses[a.ID][f.ID]; ok {
				etat = "récupéré le " + x.Quand.Local().Format("2006-01-02 15:04")
			}
			l = append(l, map[string]string{"chemin": f.Chemin, "taille": strconv.FormatInt(f.Taille, 10),
				"appareil": a.Nom, "etat": etat})
		}
	}
	for _, c := range s.etat.colis {
		etat, nom := "en attente (colis)", c.Pour
		if !c.Recu.IsZero() {
			etat = "récupéré le " + c.Recu.Local().Format("2006-01-02 15:04") + " (colis)"
		}
		if a := s.etat.app[c.Pour]; a != nil {
			nom = a.Nom
		}
		l = append(l, map[string]string{"chemin": c.Chemin, "taille": strconv.FormatInt(c.Taille, 10),
			"appareil": nom, "etat": etat})
	}
	sort.SliceStable(l, func(i, j int) bool { return l[i]["chemin"] < l[j]["chemin"] })
	return l
}
