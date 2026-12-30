package main

// Côté poste du protocole scellé, pour les tests.

import (
	"bytes"
	"crypto/ecdh"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"testing"
	"time"
)

func b64(b []byte) string { return base64.StdEncoding.EncodeToString(b) }

func (b *banc) signer(methode, uri string, corps []byte, contenu, nonce string) *http.Request {
	horo := strconv.FormatInt(time.Now().Unix(), 10)
	req, _ := http.NewRequest(methode, b.srv.URL+uri, bytes.NewReader(corps))
	req.Header.Set("X-Ramier-Appareil", b.id)
	req.Header.Set("X-Ramier-Horodatage", horo)
	req.Header.Set("X-Ramier-Nonce", nonce)
	req.Header.Set("X-Ramier-Contenu", contenu)
	req.Header.Set("X-Ramier-Signature", b64(ed25519.Sign(b.priv, messageASigner(methode, uri, horo, nonce, contenu))))
	return req
}

func (b *banc) session() (string, *session) {
	e, _ := ecdh.X25519().GenerateKey(rand.Reader)
	corps, _ := json.Marshal(map[string]string{"e": b64(e.PublicKey().Bytes())})
	r, err := http.DefaultClient.Do(b.signer("POST", "/v1/session", corps, hexsha(corps), nouvelID()))
	if err != nil {
		b.t.Fatal(err)
	}
	var v map[string]string
	json.NewDecoder(r.Body).Decode(&v)
	if r.StatusCode != 200 {
		return "", nil
	}
	d1, _ := e.ECDH(clePublique(v["f"]))
	d2, _ := e.ECDH(b.s.cle.PublicKey())
	k := deriver(append(d1, d2...), "session|"+v["session"]+"|"+b.id+"|"+b64(e.PublicKey().Bytes())+"|"+v["f"]+"|"+
		b64(b.s.cle.PublicKey().Bytes()), 96)
	return v["session"], &session{app: b.id, montant: k[:32], descend: k[32:64]}
}

func sceller(cle []byte, aad string, clair []byte) []byte {
	var o bytes.Buffer
	e := scellerFlux(&o, cle, aad)
	e.Write(clair)
	e.finir()
	return o.Bytes()
}

// requete ouvre une session, scelle, envoie, et rend la réponse ouverte.
// empreinte != "" : morceau, dont on annonce ce sha256.
func (b *banc) requete(methode, uri string, corps []byte, empreinte string) *http.Response {
	sid, ses := b.session()
	nonce := nouvelID()
	contenu := ""
	if ses != nil && (len(corps) > 0 || empreinte != "") {
		if empreinte != "" {
			h, _ := hex.DecodeString(empreinte)
			corps, contenu = append(h, corps...), contenuTrames
		}
		corps = sceller(deriver(ses.montant, "requete|"+nonce, 32), methode+" "+uri, corps)
	}
	if contenu == "" {
		contenu = hexsha(corps)
	}
	req := b.signer(methode, uri, corps, contenu, nonce)
	req.Header.Set(enteteSession, sid)
	r, err := http.DefaultClient.Do(req)
	if err != nil {
		b.t.Fatal(err)
	}
	if r.StatusCode < 300 {
		l := ouvrirFlux(r.Body, deriver(ses.descend, "reponse|"+nonce, 32), methode+" "+uri+" "+strconv.Itoa(r.StatusCode))
		clair, err := io.ReadAll(l)
		if err != nil {
			b.t.Fatalf("%s %s : réponse non scellée", methode, uri)
		}
		r.Body = io.NopCloser(bytes.NewReader(clair))
	}
	return r
}

// tenter un appairage ; rend le statut
func (b *banc) tenterAppairage(code, nom string) (int, string, ed25519.PrivateKey) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	dh, _ := ecdh.X25519().GenerateKey(rand.Reader)
	e, _ := ecdh.X25519().GenerateKey(rand.Reader)
	d, _ := e.ECDH(b.s.cle.PublicKey())
	E := b64(e.PublicKey().Bytes())
	k := deriver(d, "appairage|"+E+"|"+b64(b.s.cle.PublicKey().Bytes()), 64)
	clair, _ := json.Marshal(map[string]string{"code": code, "nom": nom, "cle": b64(pub), "dh": b64(dh.PublicKey().Bytes())})
	corps, _ := json.Marshal(map[string]string{"e": E, "boite": b64(aes256(k[:32]).Seal(nil, make([]byte, 12), clair, nil))})
	r, err := http.Post(b.srv.URL+"/v1/appairage", "application/json", bytes.NewReader(corps))
	if err != nil {
		b.t.Fatal(err)
	}
	var rep map[string]string
	json.NewDecoder(r.Body).Decode(&rep)
	if r.StatusCode != 200 {
		return r.StatusCode, "", nil
	}
	x, _ := base64.StdEncoding.DecodeString(rep["boite"])
	ouvert, err := aes256(k[32:]).Open(nil, make([]byte, 12), x, nil)
	if err != nil {
		b.t.Fatal(err)
	}
	json.Unmarshal(ouvert, &rep)
	return 200, rep["appareil"], priv
}

func TestFluxScelle(t *testing.T) {
	cle := make([]byte, 32)
	for _, n := range []int{0, 1, trame - 1, trame, trame + 1, 3 * trame} {
		clair := make([]byte, n)
		rand.Read(clair)
		c := sceller(cle, "x", clair)
		if int64(len(c)) != tailleScellee(int64(n)) {
			t.Fatalf("taille %d", n)
		}
		lireTout := func(c []byte, aad string) ([]byte, error) {
			return io.ReadAll(ouvrirFlux(bytes.NewReader(c), cle, aad))
		}
		if d, err := lireTout(c, "x"); err != nil || !bytes.Equal(d, clair) {
			t.Fatalf("%d : %v", n, err)
		}
		if _, err := lireTout(c, "y"); err == nil {
			t.Fatal("autre requête acceptée")
		}
		if _, err := lireTout(c[:len(c)-1], "x"); err == nil {
			t.Fatal("tronqué accepté")
		}
		if n > trame { // coupé pile entre deux trames, puis trames échangées
			if _, err := lireTout(c[:trame+sceau], "x"); err == nil {
				t.Fatal("coupé entre deux trames accepté")
			}
		}
		c[len(c)/2] ^= 1
		if _, err := lireTout(c, "x"); err == nil {
			t.Fatal("modifié accepté")
		}
	}
}

// rien de lisible ne passe par le relais, et une requête en clair est refusée
func TestRienEnClair(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	corps := []byte(`{"chemin":"a","taille":1,"taille_morceau":1048576}`)
	r, _ := http.DefaultClient.Do(b.signer("POST", "/v1/envois", corps, hexsha(corps), nouvelID()))
	if r.StatusCode != 401 {
		t.Fatalf("sans session : %d", r.StatusCode)
	}
	sid, _ := b.session()
	req := b.signer("POST", "/v1/envois", corps, hexsha(corps), nouvelID())
	req.Header.Set(enteteSession, sid)
	if r, _ = http.DefaultClient.Do(req); r.StatusCode != 400 {
		t.Fatalf("corps en clair : %d", r.StatusCode)
	}
	// la session d'un appareil ne sert pas à un autre
	b.appairer()
	req = b.signer("GET", "/v1/moi", nil, empreinteVide, nouvelID())
	req.Header.Set(enteteSession, sid)
	if r, _ = http.DefaultClient.Do(req); r.StatusCode != 401 {
		t.Fatalf("session d'un autre : %d", r.StatusCode)
	}
	_ = sha256.Size
}
