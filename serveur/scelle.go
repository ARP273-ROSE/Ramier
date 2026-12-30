package main

// Chiffrement de bout en bout du trajet poste ↔ serveur, SOUS le TLS : le
// relais (Cloudflare, proxy) ne voit passer que des tailles et des numéros.
//
//   - La clé X25519 du serveur est garantie par le lien d'invitation, qui en
//     porte l'empreinte : un relais malveillant ne peut pas se faire passer
//     pour lui, ni lire le code d'invitation.
//   - Session : X25519 éphémère des deux côtés + clé fixe du serveur. Les clés
//     de session ne sont jamais écrites : une clé volée plus tard n'ouvre pas
//     les échanges passés.
//   - Chaque message a sa propre clé (HKDF sur le nonce signé de la requête),
//     découpé en trames AES-256-GCM numérotées, la dernière marquée : ni
//     modification, ni troncature, ni échange de réponses.

import (
	"bufio"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base32"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strconv"
	"sync"
	"time"
)

const (
	trame          = 256 << 10
	sceau          = 16
	dureeSession   = 24 * time.Hour
	maxSessions    = 32 // par appareil
	contenuTrames  = "trames"
	enteteSession  = "X-Ramier-Session"
	versionScellee = "ramier3 "
)

var errScelle = errors.New("message scellé invalide")

var tampons = sync.Pool{New: func() any { t := make([]byte, trame+sceau); return &t }}

func deriver(secret []byte, info string, n int) []byte {
	k, err := hkdf.Key(sha256.New, secret, nil, versionScellee+info, n)
	if err != nil {
		panic(err)
	}
	return k
}

func aes256(cle []byte) cipher.AEAD {
	b, err := aes.NewCipher(cle)
	if err != nil {
		panic(err)
	}
	g, err := cipher.NewGCM(b)
	if err != nil {
		panic(err)
	}
	return g
}

func numero(n uint64, derniere bool) []byte {
	b := make([]byte, 12)
	binary.BigEndian.PutUint64(b[3:], n)
	if derniere {
		b[11] = 1
	}
	return b
}

// ---------- flux de trames ----------

type lecteurScelle struct {
	r     *bufio.Reader
	g     cipher.AEAD
	aad   []byte
	n     uint64
	tamp  *[]byte
	reste []byte
	fini  bool
}

func ouvrirFlux(r io.Reader, cle []byte, aad string) *lecteurScelle {
	return &lecteurScelle{r: bufio.NewReaderSize(r, 32<<10), g: aes256(cle), aad: []byte(aad), tamp: tampons.Get().(*[]byte)}
}

func (l *lecteurScelle) fermer() {
	if l.tamp != nil {
		tampons.Put(l.tamp)
		l.tamp, l.reste, l.fini = nil, nil, true
	}
}

func (l *lecteurScelle) Read(p []byte) (int, error) {
	for len(l.reste) == 0 {
		if l.fini {
			return 0, io.EOF
		}
		n, err := io.ReadFull(l.r, *l.tamp)
		if err != nil && !errors.Is(err, io.ErrUnexpectedEOF) {
			return 0, errScelle // coupé avant la dernière trame
		}
		derniere := err != nil
		if !derniere {
			_, err = l.r.Peek(1)
			derniere = errors.Is(err, io.EOF)
		}
		clair, err := l.g.Open((*l.tamp)[:0], numero(l.n, derniere), (*l.tamp)[:n], l.aad)
		if err != nil {
			return 0, errScelle
		}
		l.n++
		l.reste, l.fini = clair, derniere
	}
	n := copy(p, l.reste)
	l.reste = l.reste[n:]
	return n, nil
}

type ecrivainScelle struct {
	w    io.Writer
	g    cipher.AEAD
	aad  []byte
	n    uint64
	tamp *[]byte
	l    int
}

func scellerFlux(w io.Writer, cle []byte, aad string) *ecrivainScelle {
	return &ecrivainScelle{w: w, g: aes256(cle), aad: []byte(aad), tamp: tampons.Get().(*[]byte)}
}

func (e *ecrivainScelle) trame(derniere bool) error {
	t := *e.tamp
	c := e.g.Seal(t[:0], numero(e.n, derniere), t[:e.l], e.aad)
	e.n++
	e.l = 0
	_, err := e.w.Write(c)
	return err
}

func (e *ecrivainScelle) Write(p []byte) (int, error) {
	total := len(p)
	for len(p) > 0 {
		if e.l == trame { // pleine et il en vient encore : pas la dernière
			if err := e.trame(false); err != nil {
				return 0, err
			}
		}
		n := copy((*e.tamp)[e.l:trame], p)
		e.l += n
		p = p[n:]
	}
	return total, nil
}

// abandonner sans dernière trame : le destinataire verra un message tronqué
func (e *ecrivainScelle) abandonner() { tampons.Put(e.tamp) }

func (e *ecrivainScelle) finir() error {
	defer tampons.Put(e.tamp)
	return e.trame(true)
}

func tailleScellee(n int64) int64 { return n + sceau*max(1, (n+trame-1)/trame) }

// ---------- clé du serveur ----------

func (e *Etat) cleServeur() (*ecdh.PrivateKey, error) {
	chemin := filepath.Join(e.dossier, "cle_serveur.json")
	var d struct {
		Cle []byte `json:"cle"`
	}
	if err := lireJSON(chemin, &d); err != nil {
		return nil, err
	}
	if d.Cle == nil {
		k, err := ecdh.X25519().GenerateKey(rand.Reader)
		if err != nil {
			return nil, err
		}
		d.Cle = k.Bytes()
		if err := ecrireAtomique(chemin, d); err != nil {
			return nil, err
		}
	}
	return ecdh.X25519().NewPrivateKey(d.Cle)
}

// empreinteCle : 128 bits, portés par le lien d'invitation
func empreinteCle(pub *ecdh.PublicKey) string {
	h := sha256.Sum256(append([]byte("ramier3 cle"), pub.Bytes()...))
	return base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(h[:16])
}

// ---------- sessions ----------

type session struct {
	app     string
	montant []byte // poste → serveur
	descend []byte // serveur → poste
	cree    time.Time
}

type sessions struct {
	mu  sync.Mutex
	par map[string]*session
}

func (t *sessions) trouver(id string) *session {
	t.mu.Lock()
	defer t.mu.Unlock()
	s := t.par[id]
	if s == nil || time.Since(s.cree) > dureeSession {
		return nil
	}
	return s
}

func (t *sessions) ajouter(id string, s *session) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.par == nil {
		t.par = map[string]*session{}
	}
	n, vieux := 0, ""
	for k, x := range t.par {
		if time.Since(x.cree) > dureeSession {
			delete(t.par, k)
		} else if x.app == s.app {
			n++
			if vieux == "" || x.cree.Before(t.par[vieux].cree) {
				vieux = k
			}
		}
	}
	if n >= maxSessions {
		delete(t.par, vieux)
	}
	t.par[id] = s
}

func (t *sessions) oublier(app string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for k, x := range t.par {
		if x.app == app {
			delete(t.par, k)
		}
	}
}

func clePublique(b64 string) *ecdh.PublicKey {
	b, err := base64.StdEncoding.DecodeString(b64)
	if err != nil {
		return nil
	}
	k, err := ecdh.X25519().NewPublicKey(b)
	if err != nil {
		return nil
	}
	return k
}

// POST /v1/session {e} (signé) → {session, f, preuve}
func (s *Serveur) ouvrirSession(w http.ResponseWriter, r *http.Request) {
	corps, h, ok := lireCorps(w, r)
	if !ok {
		return
	}
	app, ok := s.authentifier(w, r, h)
	if !ok {
		return
	}
	var q struct {
		E string `json:"e"`
	}
	if json.Unmarshal(corps, &q) != nil {
		erreur(w, 400, "json")
		return
	}
	e := clePublique(q.E)
	f, err := ecdh.X25519().GenerateKey(rand.Reader)
	if e == nil || err != nil {
		erreur(w, 400, "cle")
		return
	}
	d1, err1 := f.ECDH(e)
	d2, err2 := s.cle.ECDH(e)
	if err1 != nil || err2 != nil {
		erreur(w, 400, "cle")
		return
	}
	id := nouvelID()
	trace := id + "|" + app.ID + "|" + q.E + "|" + base64.StdEncoding.EncodeToString(f.PublicKey().Bytes()) +
		"|" + base64.StdEncoding.EncodeToString(s.cle.PublicKey().Bytes())
	k := deriver(append(d1, d2...), "session|"+trace, 96)
	s.sessions.ajouter(id, &session{app: app.ID, montant: k[:32], descend: k[32:64], cree: time.Now()})
	m := hmac.New(sha256.New, k[64:])
	m.Write([]byte(trace))
	repondre(w, 200, map[string]string{"session": id, "f": base64.StdEncoding.EncodeToString(f.PublicKey().Bytes()),
		"preuve": base64.StdEncoding.EncodeToString(m.Sum(nil))})
}

// ---------- requêtes scellées ----------

// pli : réponse liée à une session ; tout succès est scellé (voir repondre)
type pli struct {
	http.ResponseWriter
	ses   *session
	uri   string // « MÉTHODE chemin », donnée associée au chiffrement
	nonce string
}

func (p *pli) Unwrap() http.ResponseWriter { return p.ResponseWriter }

func (p *pli) lire(r io.Reader) *lecteurScelle {
	return ouvrirFlux(r, deriver(p.ses.montant, "requete|"+p.nonce, 32), p.uri)
}

func (p *pli) ecrire(code int, taille int64) *ecrivainScelle {
	h := p.Header()
	h.Set("Content-Type", "application/octet-stream")
	h.Set("Content-Length", strconv.FormatInt(tailleScellee(taille), 10))
	h.Set("Cache-Control", "no-store, no-transform")
	h.Set("X-Content-Type-Options", "nosniff")
	p.WriteHeader(code)
	return scellerFlux(p.ResponseWriter, deriver(p.ses.descend, "reponse|"+p.nonce, 32), p.uri+" "+strconv.Itoa(code))
}

// scellee : la requête doit porter une session vivante
func (s *Serveur) scellee(f http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ses := s.sessions.trouver(r.Header.Get(enteteSession))
		if ses == nil || ses.app != r.Header.Get("X-Ramier-Appareil") {
			erreur(w, http.StatusUnauthorized, "session")
			return
		}
		f(&pli{w, ses, r.Method + " " + r.URL.RequestURI(), r.Header.Get("X-Ramier-Nonce")}, r)
	}
}

// ---------- appairage scellé ----------

// ouvrirAppairage déchiffre {e, boite} ; rend le contenu et la clé de la réponse
func (s *Serveur) ouvrirAppairage(corps []byte) ([]byte, []byte, bool) {
	var q struct{ E, Boite string }
	if json.Unmarshal(corps, &q) != nil {
		return nil, nil, false
	}
	e := clePublique(q.E)
	boite, err := base64.StdEncoding.DecodeString(q.Boite)
	if e == nil || err != nil {
		return nil, nil, false
	}
	d, err := s.cle.ECDH(e)
	if err != nil {
		return nil, nil, false
	}
	k := deriver(d, "appairage|"+q.E+"|"+base64.StdEncoding.EncodeToString(s.cle.PublicKey().Bytes()), 64)
	clair, err := aes256(k[:32]).Open(nil, make([]byte, 12), boite, nil)
	return clair, k[32:], err == nil
}
