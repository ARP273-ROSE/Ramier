package main

import (
	"bytes"
	"crypto/ecdh"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base32"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/http"
	"net/netip"
	"os"
	"path"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	version         = "1.3.1"
	morceauMin      = 1 << 20 // 1 Mio
	surcoutColis    = 28      // par morceau chiffré de bout en bout : nonce + sceau
	maxEnveloppe    = 8 << 10
	morceauMax      = 64 << 20 // 64 Mio (Cloudflare refuse > 100 Mo par requête)
	maxMorceaux     = 1 << 22  // 4 M morceaux
	maxTaille       = 1 << 46  // 64 Tio
	maxEnvoisOuvert = 512      // envois non terminés par appareil
	maxCorpsJSON    = 64 << 10
	dureeAbandon    = 30 * 24 * time.Hour // envoi sans nouvelle depuis 30 j : supprimé
)

type Serveur struct {
	etat            *Etat
	depot           *os.Root
	depotChemin     string
	marge           int64            // octets à toujours laisser libres
	cle             *ecdh.PrivateKey // identité X25519 du serveur
	sessions        sessions
	demarre         int64  // heure de démarrage (unix)
	boite           *Boite // nil : pas de boîte d'envoi
	journal         *log.Logger
	nonces          *nonces
	echecsSignature *limiteur
	echecsAppairage *limiteur
	appairageGlobal *limiteur
	relais          []netip.Prefix
	enCours         sync.Map   // "id:n" → morceau en cours d'écriture
	finMu           sync.Mutex // une seule finalisation à la fois (choix du nom final)
}

func erreur(w http.ResponseWriter, code int, motif string) {
	repondre(w, code, map[string]string{"erreur": motif})
}

func repondre(w http.ResponseWriter, code int, v any) {
	if p, ok := w.(*pli); ok && code < 300 {
		b, _ := json.Marshal(v)
		e := p.ecrire(code, int64(len(b)))
		e.Write(b)
		e.finir()
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(v)
}

// lit un petit corps JSON (déchiffré s'il est scellé), renvoie aussi le sha256
// des octets reçus (pour la signature)
func lireCorps(w http.ResponseWriter, r *http.Request) ([]byte, string, bool) {
	// un petit corps arrive vite : pas de connexion tenue ouverte au goutte-à-goutte
	c := http.NewResponseController(w)
	c.SetReadDeadline(time.Now().Add(30 * time.Second))
	defer c.SetReadDeadline(time.Time{})
	corps, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxCorpsJSON))
	if err != nil {
		erreur(w, http.StatusRequestEntityTooLarge, "corps_trop_grand")
		return nil, "", false
	}
	h := sha256.Sum256(corps)
	if p, ok := w.(*pli); ok {
		l := p.lire(bytes.NewReader(corps))
		defer l.fermer()
		if corps, err = io.ReadAll(l); err != nil {
			erreur(w, 400, "scelle")
			return nil, "", false
		}
	}
	return corps, hex.EncodeToString(h[:]), true
}

func (s *Serveur) Routes() http.Handler {
	m := http.NewServeMux()
	m.HandleFunc("GET /v1/sante", func(w http.ResponseWriter, r *http.Request) {
		repondre(w, 200, map[string]any{"ok": true, "heure": time.Now().Unix(),
			"cle": base64.StdEncoding.EncodeToString(s.cle.PublicKey().Bytes())})
	})
	m.HandleFunc("POST /v1/appairage", s.appairer)
	m.HandleFunc("POST /v1/session", s.ouvrirSession)
	m.HandleFunc("GET /v1/moi", s.scellee(s.moi))
	m.HandleFunc("POST /v1/envois", s.scellee(s.creerEnvoi))
	m.HandleFunc("GET /v1/envois/{id}", s.scellee(s.lireEnvoi))
	m.HandleFunc("PUT /v1/envois/{id}/{n}", s.scellee(s.recevoirMorceau))
	m.HandleFunc("POST /v1/envois/{id}/fin", s.scellee(s.terminer))
	m.HandleFunc("DELETE /v1/envois/{id}", s.scellee(s.annuler))
	m.HandleFunc("GET /v1/colis", s.scellee(s.listerColis))
	m.HandleFunc("DELETE /v1/colis/{id}", s.scellee(s.annulerColis))
	m.HandleFunc("GET /v1/boite", s.scellee(s.listerBoite))
	m.HandleFunc("GET /v1/boite/{id}/{n}", s.scellee(s.envoyerMorceau))
	m.HandleFunc("POST /v1/boite/{id}/recu", s.scellee(s.accuser))
	m.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { erreur(w, 404, "introuvable") })
	return m
}

// ---------- appairage ----------

func normaliserCode(c string) string {
	c = strings.ToUpper(c)
	c = strings.NewReplacer("-", "", " ", "").Replace(c)
	return c
}

func empreinteCode(c string) string {
	h := sha256.Sum256([]byte("ramier-invitation:" + normaliserCode(c)))
	return hex.EncodeToString(h[:])
}

func nouveauCode() string {
	b := make([]byte, 16)
	rand.Read(b)
	t := base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(b)[:25] // 125 bits
	return t[0:5] + "-" + t[5:10] + "-" + t[10:15] + "-" + t[15:20] + "-" + t[20:25]
}

func nouvelID() string {
	b := make([]byte, 16)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func (s *Serveur) appairer(w http.ResponseWriter, r *http.Request) {
	ip := s.ipClient(r)
	if s.echecsAppairage.Bloque(ip) || s.appairageGlobal.Bloque("tous") {
		erreur(w, http.StatusTooManyRequests, "trop_de_tentatives")
		return
	}
	corps, _, ok := lireCorps(w, r)
	if !ok {
		return
	}
	var q struct {
		Code string `json:"code"`
		Nom  string `json:"nom"`
		Cle  string `json:"cle"`
		Dh   string `json:"dh"`
	}
	corps, cleReponse, ok := s.ouvrirAppairage(corps)
	if !ok {
		s.echecsAppairage.Compter(ip)
		erreur(w, 400, "scelle")
		return
	}
	if json.Unmarshal(corps, &q) != nil {
		erreur(w, 400, "json")
		return
	}
	cle, err := base64.StdEncoding.DecodeString(q.Cle)
	dh := clePublique(q.Dh)
	if err != nil || len(cle) != ed25519.PublicKeySize || dh == nil {
		erreur(w, 400, "cle")
		return
	}
	nom := strings.TrimSpace(strings.Map(sansControle, q.Nom))
	if nom == "" || len(nom) > 100 {
		nom = "poste"
	}
	emp := empreinteCode(q.Code)
	s.etat.mu.Lock()
	inv := s.etat.inv[emp]
	if inv == nil || inv.Utilisee || time.Now().After(inv.Expire) {
		s.etat.mu.Unlock()
		s.echecsAppairage.Compter(ip)
		s.appairageGlobal.Compter("tous")
		s.journal.Printf("appairage refusé depuis %s", ip)
		erreur(w, 403, "invitation_invalide")
		return
	}
	inv.Utilisee = true
	a := &Appareil{ID: nouvelID(), Nom: nom, Cle: cle, Dh: dh.Bytes(), Cree: time.Now().UTC(), VuLe: time.Now().UTC(), Invitation: inv.Libelle, Reception: inv.Reception, Boite: inv.Boite, Expedition: inv.Expedition}
	s.etat.app[a.ID] = a
	err1 := s.etat.sauverInvitations()
	err2 := s.etat.sauverAppareils()
	s.etat.mu.Unlock()
	if err1 != nil || err2 != nil {
		erreur(w, 500, "etat")
		return
	}
	s.journal.Printf("appareil appairé : %s « %s » (invitation %s) depuis %s", a.ID, nom, inv.Libelle, ip)
	rep, _ := json.Marshal(map[string]string{"appareil": a.ID})
	repondre(w, 200, map[string]string{"boite": base64.StdEncoding.EncodeToString(
		aes256(cleReponse).Seal(nil, make([]byte, 12), rep, nil))})
}

// ---------- espace disque ----------

func (s *Serveur) espaceLibre() int64 {
	var st syscall.Statfs_t
	if syscall.Statfs(s.depotChemin, &st) != nil {
		return 0
	}
	libre := int64(st.Bavail) * int64(st.Bsize)
	// les envois en cours vont encore consommer leurs morceaux manquants
	s.etat.mu.Lock()
	for _, e := range s.etat.envois {
		for i, h := range e.Empreintes {
			if h == "" {
				libre -= e.LongueurMorceau(i)
			}
		}
	}
	s.etat.mu.Unlock()
	return libre - s.marge
}

func (s *Serveur) moi(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	libre := s.espaceLibre()
	if libre < 0 {
		libre = 0
	}
	repondre(w, 200, map[string]any{"appareil": app.ID, "nom": app.Nom, "libre": libre,
		"version": version, "morceau_max": morceauMax, "destinataires": s.destinataires(app)})
}

// ---------- envois ----------

func vueEnvoi(e *Envoi) map[string]any {
	bits := make([]byte, (e.NbMorceaux+7)/8)
	for i, h := range e.Empreintes {
		if h != "" {
			bits[i/8] |= 1 << (i % 8)
		}
	}
	return map[string]any{"id": e.ID, "chemin": e.Chemin, "taille": e.Taille, "taille_morceau": e.TailleMorc,
		"nb_morceaux": e.NbMorceaux, "recus": base64.StdEncoding.EncodeToString(bits)}
}

func (s *Serveur) creerEnvoi(w http.ResponseWriter, r *http.Request) {
	corps, h, ok := lireCorps(w, r)
	if !ok {
		return
	}
	app, ok := s.authentifier(w, r, h)
	if !ok {
		return
	}
	var q struct {
		Chemin  string `json:"chemin"`
		Taille  int64  `json:"taille"`
		Morceau int64  `json:"taille_morceau"`
		Modifie int64  `json:"modifie"`
		Pour    string `json:"pour"`
		Env     string `json:"enveloppe"`
	}
	if json.Unmarshal(corps, &q) != nil {
		erreur(w, 400, "json")
		return
	}
	chemin, maxi := "", int64(morceauMax)
	if q.Pour == "" {
		var err error
		if chemin, err = assainirChemin(q.Chemin); err != nil {
			erreur(w, 400, "chemin")
			return
		}
		if fichierPiege(chemin) {
			erreur(w, 400, "raccourci")
			return
		}
		q.Env = ""
	} else { // chiffré de bout en bout : le serveur ne connaît ni le nom ni la date
		if _, err := base64.StdEncoding.DecodeString(q.Env); err != nil || q.Env == "" || len(q.Env) > maxEnveloppe {
			erreur(w, 400, "enveloppe")
			return
		}
		q.Modifie, maxi = 0, morceauMax+surcoutColis
	}
	if q.Taille < 0 || q.Taille > maxTaille || q.Morceau < morceauMin || q.Morceau > maxi {
		erreur(w, 400, "taille")
		return
	}
	nb := int((q.Taille + q.Morceau - 1) / q.Morceau)
	if nb > maxMorceaux {
		erreur(w, 400, "trop_de_morceaux")
		return
	}
	if q.Pour != "" {
		s.etat.mu.Lock()
		permis := app.Expedition && s.etat.peutRecevoir(q.Pour)
		s.etat.mu.Unlock()
		if !permis {
			erreur(w, 403, "destinataire")
			return
		}
	}
	// reprise : même appareil, même chemin, même taille, même découpage, même
	// date de modification (un fichier modifié ne reprend pas l'ancien envoi)
	s.etat.mu.Lock()
	ouverts := 0
	for _, e := range s.etat.envois {
		if e.Appareil != app.ID {
			continue
		}
		ouverts++
		if e.Chemin == chemin && e.Taille == q.Taille && e.TailleMorc == q.Morceau && e.Modifie == q.Modifie && e.Pour == q.Pour && e.Enveloppe == q.Env {
			v := vueEnvoi(e)
			s.etat.mu.Unlock()
			v["reprise"] = true
			repondre(w, 200, v)
			return
		}
	}
	s.etat.mu.Unlock()
	if ouverts >= maxEnvoisOuvert {
		erreur(w, 429, "trop_d_envois_ouverts")
		return
	}
	if q.Taille > s.espaceLibre() {
		erreur(w, 507, "disque_plein")
		return
	}
	env := &Envoi{ID: nouvelID(), Appareil: app.ID, Chemin: chemin, Taille: q.Taille, TailleMorc: q.Morceau,
		NbMorceaux: nb, Empreintes: make([]string, nb), Pour: q.Pour, Enveloppe: q.Env, Modifie: q.Modifie, Cree: time.Now().UTC(), Maj: time.Now().UTC()}
	// fichier partiel (creux) sur le même disque que la destination : la
	// finalisation est un simple renommage, sans recopie
	err := s.depot.MkdirAll(dossierEnCours, 0o700)
	if err != nil {
		s.journal.Printf("création %s : %v", dossierEnCours, err)
		erreur(w, 500, "disque")
		return
	}
	f, err := s.depot.OpenFile(path.Join(dossierEnCours, env.ID+".part"), os.O_RDWR|os.O_CREATE|os.O_EXCL, 0o600)
	if err == nil {
		err = f.Truncate(q.Taille)
		f.Close()
	}
	if err != nil {
		s.journal.Printf("fichier partiel %s : %v", env.ID, err)
		erreur(w, 500, "disque")
		return
	}
	s.etat.mu.Lock()
	err = s.etat.CreerEnvoi(env)
	v := vueEnvoi(env)
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	if env.Pour != "" {
		chemin = "(chiffré)"
	}
	s.journal.Printf("envoi %s ouvert : %s (%d octets, %d morceaux) par %s", env.ID, chemin, q.Taille, nb, app.Nom)
	repondre(w, 201, v)
}

// envoiDe renvoie l'envoi s'il appartient à l'appareil (404 sinon, sans dire
// s'il existe pour un autre appareil)
func (s *Serveur) envoiDe(app *Appareil, id string) *Envoi {
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	e := s.etat.envois[id]
	if e == nil || e.Appareil != app.ID {
		return nil
	}
	return e
}

func (s *Serveur) lireEnvoi(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	e := s.envoiDe(app, r.PathValue("id"))
	if e == nil {
		erreur(w, 404, "envoi_inconnu")
		return
	}
	s.etat.mu.Lock()
	v := vueEnvoi(e)
	s.etat.mu.Unlock()
	repondre(w, 200, v)
}

// Corps d'un morceau, une fois ouvert : sha256 (32 octets) puis les données.
// Le chiffrement authentifie chaque trame ; l'empreinte est recalculée sur ce
// qui est réellement écrit.
func (s *Serveur) recevoirMorceau(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, contenuTrames)
	if !ok {
		return
	}
	e := s.envoiDe(app, r.PathValue("id"))
	if e == nil {
		erreur(w, 404, "envoi_inconnu")
		return
	}
	n, err := strconv.Atoi(r.PathValue("n"))
	if err != nil || n < 0 || n >= e.NbMorceaux {
		erreur(w, 400, "morceau")
		return
	}
	attendu := e.LongueurMorceau(n)
	if r.ContentLength >= 0 && r.ContentLength != tailleScellee(attendu+sha256.Size) {
		erreur(w, 400, "longueur")
		return
	}
	cle := e.ID + ":" + strconv.Itoa(n)
	if _, pris := s.enCours.LoadOrStore(cle, true); pris {
		erreur(w, 409, "morceau_en_cours")
		return
	}
	defer s.enCours.Delete(cle)
	// un morceau de 64 Mio sur une ligne lente : jusqu'à 15 min
	http.NewResponseController(w).SetReadDeadline(time.Now().Add(15 * time.Minute))
	defer http.NewResponseController(w).SetReadDeadline(time.Time{})
	flux := w.(*pli).lire(r.Body)
	defer flux.fermer()
	var brute [sha256.Size]byte
	if _, err := io.ReadFull(flux, brute[:]); err != nil {
		erreur(w, 400, "scelle")
		return
	}
	annonce := hex.EncodeToString(brute[:])
	// lu APRÈS avoir réservé le morceau : un morceau vérifié n'est plus jamais
	// réécrit, ses octets restent ceux de l'empreinte enregistrée
	s.etat.mu.Lock()
	deja := e.Empreintes[n]
	s.etat.mu.Unlock()
	if deja != "" && deja != annonce {
		erreur(w, 422, "morceau_different")
		return
	}
	if deja == annonce {
		io.Copy(io.Discard, flux)
		repondre(w, 200, map[string]any{"ok": true, "deja": true})
		return
	}
	f, err := s.depot.OpenFile(path.Join(dossierEnCours, e.ID+".part"), os.O_WRONLY, 0)
	if err != nil {
		erreur(w, 410, "envoi_disparu")
		return
	}
	defer f.Close()
	hach := sha256.New()
	ecrit, err := io.Copy(io.NewOffsetWriter(f, int64(n)*e.TailleMorc),
		io.TeeReader(io.LimitReader(flux, attendu+1), hach))
	if err != nil || ecrit != attendu {
		erreur(w, 400, "longueur")
		return
	}
	recu := hex.EncodeToString(hach.Sum(nil))
	if recu != annonce {
		s.journal.Printf("morceau %s abîmé en route (empreinte différente)", cle)
		erreur(w, 422, "empreinte_differente")
		return
	}
	if err := f.Sync(); err != nil {
		erreur(w, 500, "disque")
		return
	}
	s.etat.mu.Lock()
	err = s.etat.MarquerMorceau(e, n, recu)
	s.etat.mu.Unlock()
	if err != nil {
		erreur(w, 500, "etat")
		return
	}
	repondre(w, 200, map[string]any{"ok": true})
}

// empreinte finale = sha256 de la suite des empreintes (brutes) des morceaux :
// le client la calcule en lisant son fichier, le serveur sans relire le disque
func empreinteFinale(e *Envoi) string {
	h := sha256.New()
	for _, x := range e.Empreintes {
		b, _ := hex.DecodeString(x)
		h.Write(b)
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (s *Serveur) terminer(w http.ResponseWriter, r *http.Request) {
	corps, h, ok := lireCorps(w, r)
	if !ok {
		return
	}
	app, ok := s.authentifier(w, r, h)
	if !ok {
		return
	}
	var q struct {
		Empreinte string `json:"empreinte"`
	}
	if json.Unmarshal(corps, &q) != nil {
		erreur(w, 400, "json")
		return
	}
	e := s.envoiDe(app, r.PathValue("id"))
	if e == nil {
		erreur(w, 404, "envoi_inconnu")
		return
	}
	s.etat.mu.Lock()
	manque := len(e.Manquants())
	finale := empreinteFinale(e)
	s.etat.mu.Unlock()
	if manque > 0 {
		erreur(w, 409, "morceaux_manquants")
		return
	}
	if !strings.EqualFold(q.Empreinte, finale) {
		erreur(w, 422, "empreinte_finale")
		return
	}
	s.finMu.Lock()
	defer s.finMu.Unlock()
	if s.envoiDe(app, e.ID) == nil { // terminé entre-temps par une requête jumelle
		erreur(w, 404, "envoi_inconnu")
		return
	}
	partiel := path.Join(dossierEnCours, e.ID+".part")
	if _, err := s.depot.Lstat(partiel); err == nil {
		s.depot.Chmod(partiel, 0o664)
		if e.Modifie > 0 {
			t := time.Unix(e.Modifie, 0)
			s.depot.Chtimes(partiel, t, t)
		}
	} else if e.Pour == "" && errors.Is(err, fs.ErrNotExist) {
		// rangé juste avant une coupure, ou effacé à la main : le client recommence
		s.supprimer(e)
		erreur(w, 410, "envoi_disparu")
		return
	}
	if e.Pour != "" {
		s.terminerColis(w, app, e)
		return
	}
	if dir := path.Dir(e.Chemin); dir != "." {
		if err := s.depot.MkdirAll(dir, 0o775); err != nil {
			s.journal.Printf("dossier %s : %v", dir, err)
			erreur(w, 500, "disque")
			return
		}
	}
	final := e.Chemin
	for i := 2; ; i++ {
		if _, err := s.depot.Lstat(final); errors.Is(err, fs.ErrNotExist) {
			break
		}
		if i > 10000 {
			erreur(w, 500, "nom")
			return
		}
		final = variante(e.Chemin, i)
	}
	if err := s.depot.Rename(partiel, final); err != nil {
		s.journal.Printf("renommage %s : %v", final, err)
		erreur(w, 500, "disque")
		return
	}
	if d, err := s.depot.Open(path.Dir(final)); err == nil {
		d.Sync()
		d.Close()
	}
	s.etat.mu.Lock()
	s.etat.SupprimerEnvoi(e.ID)
	s.etat.mu.Unlock()
	s.journal.Printf("REÇU %s (%d octets) de %s, empreinte %s", final, e.Taille, app.Nom, finale)
	repondre(w, 200, map[string]any{"ok": true, "chemin": final})
}

func (s *Serveur) annuler(w http.ResponseWriter, r *http.Request) {
	app, ok := s.authentifier(w, r, empreinteVide)
	if !ok {
		return
	}
	e := s.envoiDe(app, r.PathValue("id"))
	if e == nil {
		erreur(w, 404, "envoi_inconnu")
		return
	}
	s.supprimer(e)
	s.journal.Printf("envoi %s annulé (%s)", e.ID, e.Chemin)
	repondre(w, 200, map[string]any{"ok": true})
}

func (s *Serveur) supprimer(e *Envoi) {
	s.depot.Remove(path.Join(dossierEnCours, e.ID+".part"))
	s.etat.mu.Lock()
	if s.etat.colis[e.ID] != nil { // finalisation commencée puis abandonnée
		delete(s.etat.colis, e.ID)
		s.etat.sauverColis()
		s.depot.Remove(path.Join(dossierEnCours, e.ID+".colis"))
	}
	s.etat.SupprimerEnvoi(e.ID)
	s.etat.mu.Unlock()
}

// ménage : envois abandonnés, fichiers partiels orphelins
func (s *Serveur) menage() {
	s.menageAccuses()
	garder := s.menageColis()
	s.etat.mu.Lock()
	var vieux []*Envoi
	connus := map[string]bool{}
	for id, e := range s.etat.envois {
		connus[id+".part"] = true
		if time.Since(e.Maj) > dureeAbandon {
			vieux = append(vieux, e)
		}
	}
	s.etat.mu.Unlock()
	for _, e := range vieux {
		s.journal.Printf("envoi %s abandonné depuis 30 j, supprimé (%s)", e.ID, e.Chemin)
		s.supprimer(e)
	}
	if d, err := s.depot.Open(dossierEnCours); err == nil {
		noms, _ := d.Readdirnames(-1)
		d.Close()
		for _, n := range noms {
			if strings.HasSuffix(n, ".part") && !connus[n] || strings.HasSuffix(n, ".colis") && !garder[n] {
				s.journal.Printf("fichier partiel orphelin supprimé : %s", n)
				s.depot.Remove(path.Join(dossierEnCours, n))
			}
		}
	}
}

func (s *Serveur) creerInvitation(libelle string, duree time.Duration, droits ...string) (string, error) {
	inv := &Invitation{Libelle: libelle, Expire: time.Now().Add(duree).UTC()}
	for _, d := range droits {
		switch d {
		case "reception":
			inv.Reception = true
		case "boite": // le dossier n'a de sens que pour qui peut recevoir
			inv.Reception, inv.Boite = true, true
		case "expedition":
			inv.Expedition = true
		default:
			return "", fmt.Errorf("droit inconnu : %s", d)
		}
	}
	code := nouveauCode()
	inv.Empreinte = empreinteCode(code)
	s.etat.mu.Lock()
	defer s.etat.mu.Unlock()
	for k, inv := range s.etat.inv { // ménage des invitations mortes
		if time.Since(inv.Expire) > 30*24*time.Hour {
			delete(s.etat.inv, k)
		}
	}
	s.etat.inv[inv.Empreinte] = inv
	if err := s.etat.sauverInvitations(); err != nil {
		return "", err
	}
	return code, nil
}

// revoquer coupe l'appareil et efface ce qu'il avait en route : ses envois
// inachevés, ses colis pas encore récupérés et ceux qui l'attendaient.
func (s *Serveur) revoquer(id string) error {
	s.finMu.Lock() // aucune finalisation pendant ce temps
	defer s.finMu.Unlock()
	s.etat.mu.Lock()
	a := s.etat.app[id]
	if a == nil {
		s.etat.mu.Unlock()
		return fmt.Errorf("appareil inconnu")
	}
	a.Revoque = true
	s.sessions.oublier(id)
	err := s.etat.sauverAppareils()
	var envois []*Envoi
	for _, e := range s.etat.envois {
		if e.Appareil == id || e.Pour == id {
			envois = append(envois, e)
		}
	}
	var colis []*Colis
	for k, c := range s.etat.colis {
		if (c.De == id || c.Pour == id) && c.Recu.IsZero() {
			colis = append(colis, c)
			delete(s.etat.colis, k)
		}
	}
	if len(colis) > 0 {
		s.etat.sauverColis()
	}
	s.etat.mu.Unlock()
	for _, e := range envois {
		s.supprimer(e)
	}
	for _, c := range colis {
		s.depot.Remove(c.fichier())
	}
	return err
}
