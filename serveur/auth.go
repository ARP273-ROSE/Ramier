package main

// Authentification : chaque appareil a sa clé Ed25519 (créée sur le poste,
// la clé privée ne quitte jamais le poste). Chaque requête est signée :
//
//   RAMIER1\n<MÉTHODE>\n<chemin?requête>\n<horodatage>\n<nonce>\n<sha256 du corps>
//
// Horodatage à ±5 min (le 401 renvoie l'heure du serveur pour que le client
// corrige un décalage), nonce à usage unique : une requête interceptée ne peut
// pas être rejouée. Pour un morceau, l'empreinte signée est vérifiée contre
// les octets reçus avant que le morceau ne compte.

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"net"
	"net/http"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"
)

const fenetreHorloge = 5 * time.Minute

func messageASigner(methode, uri, horodatage, nonce, contenu string) []byte {
	return []byte("RAMIER1\n" + methode + "\n" + uri + "\n" + horodatage + "\n" + nonce + "\n" + contenu)
}

type nonces struct {
	mu  sync.Mutex
	vus map[string]time.Time
}

func (n *nonces) premierUsage(cle string) bool {
	n.mu.Lock()
	defer n.mu.Unlock()
	now := time.Now()
	if len(n.vus) > 200000 { // ménage
		for k, t := range n.vus {
			if now.Sub(t) > 2*fenetreHorloge {
				delete(n.vus, k)
			}
		}
	}
	if _, ok := n.vus[cle]; ok {
		return false
	}
	n.vus[cle] = now
	return true
}

// limiteur à fenêtre fixe par clé (IP)
type limiteur struct {
	mu      sync.Mutex
	max     int
	fenetre time.Duration
	compte  map[string]*compteur
}

type compteur struct {
	debut time.Time
	n     int
}

func nouveauLimiteur(max int, fenetre time.Duration) *limiteur {
	return &limiteur{max: max, fenetre: fenetre, compte: map[string]*compteur{}}
}

// Bloque indique si la clé a dépassé son quota (sans compter).
func (l *limiteur) Bloque(cle string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	c := l.compte[cle]
	return c != nil && time.Since(c.debut) < l.fenetre && c.n >= l.max
}

// Compter enregistre un échec.
func (l *limiteur) Compter(cle string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.compte) > 100000 {
		for k, c := range l.compte {
			if time.Since(c.debut) >= l.fenetre {
				delete(l.compte, k)
			}
		}
	}
	c := l.compte[cle]
	if c == nil || time.Since(c.debut) >= l.fenetre {
		l.compte[cle] = &compteur{debut: time.Now(), n: 1}
		return
	}
	c.n++
}

// IP réelle du visiteur : X-Forwarded-For n'est lu que si la connexion vient
// d'un relais de confiance, en remontant depuis la droite.
func (s *Serveur) ipClient(r *http.Request) string {
	hote, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		hote = r.RemoteAddr
	}
	ip, err := netip.ParseAddr(hote)
	if err != nil || !s.deConfiance(ip) {
		return hote
	}
	// derrière Cloudflare : l'adresse du visiteur telle que Cloudflare l'a vue
	if a, err := netip.ParseAddr(strings.TrimSpace(r.Header.Get("CF-Connecting-IP"))); err == nil {
		return a.String()
	}
	chaine := strings.Split(r.Header.Get("X-Forwarded-For"), ",")
	for i := len(chaine) - 1; i >= 0; i-- {
		a, err := netip.ParseAddr(strings.TrimSpace(chaine[i]))
		if err != nil {
			break
		}
		if !s.deConfiance(a) {
			return a.String()
		}
	}
	return hote
}

func (s *Serveur) deConfiance(ip netip.Addr) bool {
	ip = ip.Unmap()
	for _, p := range s.relais {
		if p.Contains(ip) {
			return true
		}
	}
	return false
}

// authentifier vérifie la signature. contenu = sha256 hex du corps (déjà
// calculé pour un petit corps JSON ; pour un morceau, l'empreinte annoncée,
// comparée ensuite aux octets reçus).
func (s *Serveur) authentifier(w http.ResponseWriter, r *http.Request, contenu string) (*Appareil, bool) {
	ip := s.ipClient(r)
	// Une adresse bloquée ne bloque que les MAUVAISES signatures : un voisin
	// derrière la même box ne peut pas couper l'accès d'un poste en règle.
	refus := func(code string) (*Appareil, bool) {
		if s.echecsSignature.Bloque(ip) { // sans écrire : le journal ne se noie pas
			erreur(w, http.StatusTooManyRequests, "trop_de_tentatives")
			return nil, false
		}
		s.echecsSignature.Compter(ip)
		w.Header().Set("X-Ramier-Heure", strconv.FormatInt(time.Now().Unix(), 10))
		s.journal.Printf("refus %s %s %q : %s", ip, r.Method, r.URL.Path, code)
		erreur(w, http.StatusUnauthorized, code)
		return nil, false
	}
	id := r.Header.Get("X-Ramier-Appareil")
	horo := r.Header.Get("X-Ramier-Horodatage")
	nonce := r.Header.Get("X-Ramier-Nonce")
	sigTxt := r.Header.Get("X-Ramier-Signature")
	if r.Header.Get("X-Ramier-Contenu") != contenu {
		return refus("contenu")
	}
	if len(nonce) < 32 || len(nonce) > 64 {
		return refus("nonce")
	}
	if _, err := hex.DecodeString(nonce); err != nil {
		return refus("nonce")
	}
	t, err := strconv.ParseInt(horo, 10, 64)
	if err != nil {
		return refus("horodatage")
	}
	if d := time.Since(time.Unix(t, 0)); d > fenetreHorloge || d < -fenetreHorloge {
		return refus("horloge")
	}
	// les nonces ne survivent pas à un redémarrage : ce qui a été signé avant
	// est refusé (le client recale son horloge et signe de nouveau)
	if t < s.demarre {
		return refus("horloge")
	}
	sig, err := base64.StdEncoding.DecodeString(sigTxt)
	if err != nil || len(sig) != ed25519.SignatureSize {
		return refus("signature")
	}
	app, cle := s.etat.Appareil(id)
	if app == nil {
		return refus("appareil_inconnu")
	}
	if !ed25519.Verify(cle, messageASigner(r.Method, r.URL.RequestURI(), horo, nonce, contenu), sig) {
		return refus("signature")
	}
	if p, ok := w.(*pli); ok && p.ses.app != app.ID {
		return refus("session")
	}
	if !s.nonces.premierUsage(id + ":" + nonce) {
		return refus("rejeu")
	}
	s.etat.Vu(id)
	return app, true
}
