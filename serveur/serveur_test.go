package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"
)

type banc struct {
	t     *testing.T
	s     *Serveur
	srv   *httptest.Server
	depot string
	etat  string
	id    string
	priv  ed25519.PrivateKey
}

func nouveauBanc(t *testing.T) *banc {
	t.Helper()
	b := &banc{t: t, depot: t.TempDir(), etat: t.TempDir()}
	b.demarrer()
	return b
}

func (b *banc) demarrer() {
	etat, err := ouvrirEtat(b.etat)
	if err != nil {
		b.t.Fatal(err)
	}
	racine, err := os.OpenRoot(b.depot)
	if err != nil {
		b.t.Fatal(err)
	}
	b.s = &Serveur{etat: etat, depot: racine, depotChemin: b.depot, journal: log.New(io.Discard, "", 0),
		nonces: &nonces{vus: map[string]time.Time{}}, echecsSignature: nouveauLimiteur(1000, time.Minute),
		echecsAppairage: nouveauLimiteur(5, time.Hour), appairageGlobal: nouveauLimiteur(30, time.Hour)}
	b.srv = httptest.NewServer(b.s.Routes())
	b.t.Cleanup(b.srv.Close)
}

func (b *banc) redemarrer() {
	b.srv.Close()
	b.demarrer()
}

func (b *banc) appairer() {
	code, err := b.s.creerInvitation("test", time.Hour, false)
	if err != nil {
		b.t.Fatal(err)
	}
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	corps, _ := json.Marshal(map[string]string{"code": code, "nom": "banc", "cle": base64.StdEncoding.EncodeToString(pub)})
	r, err := http.Post(b.srv.URL+"/v1/appairage", "application/json", bytes.NewReader(corps))
	if err != nil || r.StatusCode != 200 {
		b.t.Fatalf("appairage : %v %v", err, r.StatusCode)
	}
	var rep map[string]string
	json.NewDecoder(r.Body).Decode(&rep)
	b.id, b.priv = rep["appareil"], priv
}

func hexsha(d []byte) string { h := sha256.Sum256(d); return hex.EncodeToString(h[:]) }

func (b *banc) requete(methode, uri string, corps []byte, contenu string) *http.Response {
	if contenu == "" {
		contenu = hexsha(corps)
	}
	nonce := make([]byte, 16)
	rand.Read(nonce)
	n := hex.EncodeToString(nonce)
	horo := strconv.FormatInt(time.Now().Unix(), 10)
	req, _ := http.NewRequest(methode, b.srv.URL+uri, bytes.NewReader(corps))
	req.Header.Set("X-Ramier-Appareil", b.id)
	req.Header.Set("X-Ramier-Horodatage", horo)
	req.Header.Set("X-Ramier-Nonce", n)
	req.Header.Set("X-Ramier-Contenu", contenu)
	req.Header.Set("X-Ramier-Signature", base64.StdEncoding.EncodeToString(
		ed25519.Sign(b.priv, messageASigner(methode, uri, horo, n, contenu))))
	r, err := http.DefaultClient.Do(req)
	if err != nil {
		b.t.Fatal(err)
	}
	return r
}

func lire(r *http.Response) map[string]any {
	defer r.Body.Close()
	var m map[string]any
	json.NewDecoder(r.Body).Decode(&m)
	return m
}

const mo = 1 << 20

// envoie data sous `chemin`, morceaux dans le désordre et en parallèle,
// en sautant ceux de `sauter` ; renvoie l'id
func (b *banc) envoyer(chemin string, data []byte, morceau int64, sauter map[int]bool) (string, map[string]any) {
	corps, _ := json.Marshal(map[string]any{"chemin": chemin, "taille": len(data), "taille_morceau": morceau, "modifie": 1700000000})
	r := b.requete("POST", "/v1/envois", corps, "")
	v := lire(r)
	if r.StatusCode != 201 && r.StatusCode != 200 {
		b.t.Fatalf("création %d %v", r.StatusCode, v)
	}
	id := v["id"].(string)
	nb := int(v["nb_morceaux"].(float64))
	var wg sync.WaitGroup
	for i := nb - 1; i >= 0; i-- {
		if sauter[i] {
			continue
		}
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			deb := int64(i) * morceau
			fin := min(deb+morceau, int64(len(data)))
			m := data[deb:fin]
			r := b.requete("PUT", fmt.Sprintf("/v1/envois/%s/%d", id, i), m, hexsha(m))
			if r.StatusCode != 200 {
				b.t.Errorf("morceau %d : %d %v", i, r.StatusCode, lire(r))
				return
			}
			r.Body.Close()
		}(i)
	}
	wg.Wait()
	return id, v
}

func finale(data []byte, morceau int64) string {
	h := sha256.New()
	for deb := int64(0); deb < int64(len(data)); deb += morceau {
		s := sha256.Sum256(data[deb:min(deb+morceau, int64(len(data)))])
		h.Write(s[:])
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (b *banc) terminer(id, empreinte string) (int, map[string]any) {
	corps, _ := json.Marshal(map[string]string{"empreinte": empreinte})
	r := b.requete("POST", "/v1/envois/"+id+"/fin", corps, "")
	return r.StatusCode, lire(r)
}

func aleatoire(n int) []byte { d := make([]byte, n); rand.Read(d); return d }

func TestEnvoiCompletParallele(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	data := aleatoire(7*mo + 12345)
	id, _ := b.envoyer("Photos/Été 2026/vidéo.mp4", data, mo, nil)
	code, v := b.terminer(id, finale(data, mo))
	if code != 200 {
		t.Fatalf("fin %d %v", code, v)
	}
	lu, err := os.ReadFile(filepath.Join(b.depot, "Photos/Été 2026/vidéo.mp4"))
	if err != nil || !bytes.Equal(lu, data) {
		t.Fatal("contenu différent")
	}
	st, _ := os.Stat(filepath.Join(b.depot, "Photos/Été 2026/vidéo.mp4"))
	if st.ModTime().Unix() != 1700000000 {
		t.Fatal("date de modification non conservée")
	}
	// deuxième envoi du même nom : « vidéo (2).mp4 », l'original intact
	id2, _ := b.envoyer("Photos/Été 2026/vidéo.mp4", data[:100], mo, nil)
	if code, v := b.terminer(id2, finale(data[:100], mo)); code != 200 || v["chemin"] != "Photos/Été 2026/vidéo (2).mp4" {
		t.Fatalf("collision : %d %v", code, v)
	}
}

func TestFichierVide(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	id, _ := b.envoyer("vide.txt", nil, mo, nil)
	if code, v := b.terminer(id, finale(nil, mo)); code != 200 {
		t.Fatalf("%d %v", code, v)
	}
	if st, err := os.Stat(filepath.Join(b.depot, "vide.txt")); err != nil || st.Size() != 0 {
		t.Fatal("fichier vide absent")
	}
}

func TestRepriseApresRedemarrage(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	data := aleatoire(5 * mo)
	id, _ := b.envoyer("gros.bin", data, mo, map[int]bool{1: true, 3: true})
	if code, _ := b.terminer(id, finale(data, mo)); code != 409 {
		t.Fatal("fin acceptée avec des morceaux manquants")
	}
	b.redemarrer() // le serveur redémarre : l'état revient du journal
	id2, v := b.envoyer("gros.bin", data, mo, map[int]bool{0: true, 2: true, 4: true})
	if id2 != id || v["reprise"] != true {
		t.Fatalf("pas de reprise : %v", v)
	}
	if code, v := b.terminer(id, finale(data, mo)); code != 200 {
		t.Fatalf("%d %v", code, v)
	}
	lu, _ := os.ReadFile(filepath.Join(b.depot, "gros.bin"))
	if !bytes.Equal(lu, data) {
		t.Fatal("contenu différent après reprise")
	}
}

func TestMorceauAbime(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	corps, _ := json.Marshal(map[string]any{"chemin": "a.bin", "taille": mo, "taille_morceau": mo})
	v := lire(b.requete("POST", "/v1/envois", corps, ""))
	id := v["id"].(string)
	m := aleatoire(mo)
	annonce := hexsha(m)
	m[100] ^= 1 // abîmé en route
	r := b.requete("PUT", "/v1/envois/"+id+"/0", m, annonce)
	if r.StatusCode != 422 {
		t.Fatalf("morceau abîmé accepté : %d", r.StatusCode)
	}
	// mauvaise longueur
	r = b.requete("PUT", "/v1/envois/"+id+"/0", m[:10], hexsha(m[:10]))
	if r.StatusCode != 400 {
		t.Fatalf("longueur fausse acceptée : %d", r.StatusCode)
	}
}

func TestSecurite(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	// sans signature
	r, _ := http.Get(b.srv.URL + "/v1/moi")
	if r.StatusCode != 401 {
		t.Fatalf("sans signature : %d", r.StatusCode)
	}
	// rejeu exact d'une requête signée
	nonce := hex.EncodeToString(aleatoire(16))
	horo := strconv.FormatInt(time.Now().Unix(), 10)
	vide := hexsha(nil)
	sig := base64.StdEncoding.EncodeToString(ed25519.Sign(b.priv, messageASigner("GET", "/v1/moi", horo, nonce, vide)))
	faire := func() int {
		req, _ := http.NewRequest("GET", b.srv.URL+"/v1/moi", nil)
		for k, v := range map[string]string{"X-Ramier-Appareil": b.id, "X-Ramier-Horodatage": horo,
			"X-Ramier-Nonce": nonce, "X-Ramier-Contenu": vide, "X-Ramier-Signature": sig} {
			req.Header.Set(k, v)
		}
		r, _ := http.DefaultClient.Do(req)
		return r.StatusCode
	}
	if faire() != 200 || faire() != 401 {
		t.Fatal("rejeu non bloqué")
	}
	// autre clé que celle de l'appareil
	bon := b.priv
	_, b.priv, _ = ed25519.GenerateKey(rand.Reader)
	if r := b.requete("GET", "/v1/moi", nil, ""); r.StatusCode != 401 {
		t.Fatal("fausse clé acceptée")
	}
	b.priv = bon
	// chemins hostiles
	for _, c := range []string{"../evade.txt", "/etc/passwd", "a/../../b", ".ramier-en-cours/x", "CON.txt",
		"a\x00b", "dossier/", "x/./y", `C:\Windows\a`, "nom.", "a/b:c"} {
		corps, _ := json.Marshal(map[string]any{"chemin": c, "taille": 1, "taille_morceau": mo})
		if r := b.requete("POST", "/v1/envois", corps, ""); r.StatusCode != 400 {
			t.Errorf("chemin %q accepté (%d)", c, r.StatusCode)
		}
	}
	// lien symbolique planté dans le dépôt vers l'extérieur
	dehors := t.TempDir()
	os.Symlink(dehors, filepath.Join(b.depot, "lien"))
	id, _ := b.envoyer("lien/fuite.txt", []byte("x"), mo, nil)
	if code, _ := b.terminer(id, finale([]byte("x"), mo)); code == 200 {
		t.Fatal("écriture à travers un lien symbolique")
	}
	if _, err := os.Stat(filepath.Join(dehors, "fuite.txt")); err == nil {
		t.Fatal("fichier écrit hors du dépôt")
	}
	// un appareil ne voit pas les envois d'un autre
	idA, _ := b.envoyer("prive.bin", aleatoire(10), mo, map[int]bool{0: true})
	b.appairer() // deuxième appareil
	if r := b.requete("GET", "/v1/envois/"+idA, nil, ""); r.StatusCode != 404 {
		t.Fatal("envoi d'un autre appareil visible")
	}
	// révocation
	b.s.revoquer(b.id)
	if r := b.requete("GET", "/v1/moi", nil, ""); r.StatusCode != 401 {
		t.Fatal("appareil révoqué accepté")
	}
}

func TestInvitationUsageUnique(t *testing.T) {
	b := nouveauBanc(t)
	code, _ := b.s.creerInvitation("x", time.Hour, false)
	pub, _, _ := ed25519.GenerateKey(rand.Reader)
	essai := func(c string) int {
		corps, _ := json.Marshal(map[string]string{"code": c, "nom": "p", "cle": base64.StdEncoding.EncodeToString(pub)})
		r, _ := http.Post(b.srv.URL+"/v1/appairage", "application/json", bytes.NewReader(corps))
		return r.StatusCode
	}
	if essai(code) != 200 || essai(code) != 403 {
		t.Fatal("invitation réutilisable")
	}
	for i := 0; i < 10; i++ {
		essai("FAUX0-FAUX0-FAUX0-FAUX0-FAUX0")
	}
	code2, _ := b.s.creerInvitation("y", time.Hour, false)
	if essai(code2) != 429 {
		t.Fatal("pas de limite après des échecs répétés")
	}
}

func TestAssainir(t *testing.T) {
	ok := map[string]string{"a.txt": "a.txt", `Dossier\sous\f.jpg`: "Dossier/sous/f.jpg", "été/ß 漢字.png": "été/ß 漢字.png"}
	for e, s := range ok {
		if r, err := assainirChemin(e); err != nil || r != s {
			t.Errorf("%q → %q %v", e, r, err)
		}
	}
	if variante("a/b.tar.gz", 2) != "a/b.tar (2).gz" || variante(".bashrc", 3) != ".bashrc (3)" {
		t.Error("variante")
	}
}
