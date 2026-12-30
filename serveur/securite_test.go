package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

// Quoi qu'on envoie, un chemin accepté reste sous le dépôt et s'affiche tel qu'il est.
func FuzzChemin(f *testing.F) {
	for _, g := range []string{"a/b.txt", "../x", "/etc/passwd", "C:\\x", "a\u202egpj.exe", "\u0085", "CON", "a//b", "é/ü.t", ".ramier-en-cours/x"} {
		f.Add(g)
	}
	f.Fuzz(func(t *testing.T, brut string) {
		p, err := assainirChemin(brut)
		if err != nil {
			return
		}
		if !filepath.IsLocal(p) || !utf8.ValidString(p) || strings.ContainsAny(p, "\\:*?\"<>|\r\n\x00\u202e\u2066") ||
			strings.EqualFold(strings.Split(p, "/")[0], dossierEnCours) {
			t.Fatalf("accepté : %q → %q", brut, p)
		}
		if q, err := assainirChemin(p); err != nil || q != p {
			t.Fatalf("pas stable : %q → %q", p, q)
		}
	})
}

func (b *banc) creer(chemin string, taille int) (*http.Response, map[string]any) {
	c, _ := json.Marshal(map[string]any{"chemin": chemin, "taille": taille, "taille_morceau": mo})
	r := b.requete("POST", "/v1/envois", c, "")
	return r, lire(r)
}

func TestPiegesWindowsEtAffichage(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	for _, n := range []string{"desktop.ini", "a/Desktop.INI", "x.lnk", "x.URL", "x.scf", "x.library-ms", "photo\u202egpj.exe", "a\u009bb"} {
		if r, _ := b.creer(n, 1); r.StatusCode != 400 {
			t.Errorf("%q accepté : %d", n, r.StatusCode)
		}
	}
}

// un morceau vérifié ne peut plus être remplacé
func TestMorceauVerifieImmuable(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	_, v := b.creer("a", 4)
	u := fmt.Sprintf("/v1/envois/%s/0", v["id"])
	b.requete("PUT", u, []byte("vrai"), hexsha([]byte("vrai")))
	if r := b.requete("PUT", u, []byte("faux"), hexsha([]byte("faux"))); r.StatusCode != 422 {
		t.Fatalf("remplacé : %d", r.StatusCode)
	}
	if r := b.requete("PUT", u, []byte("faux"), hexsha([]byte("vrai"))); r.StatusCode != 200 {
		t.Fatalf("répétition : %d", r.StatusCode)
	}
	if d, _ := os.ReadFile(filepath.Join(b.depot, dossierEnCours, v["id"].(string)+".part")); string(d) != "vrai" {
		t.Fatalf("contenu %q", d)
	}
}

// des signatures fausses en rafale ne coupent pas un poste en règle à la même adresse
func TestRafaleNeCoupePasLesAutres(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	b.s.echecsSignature = nouveauLimiteur(5, time.Minute)
	var codes [600]int
	for range 20 {
		r, _ := http.Post(b.srv.URL+"/v1/session", "", strings.NewReader("{}"))
		codes[r.StatusCode]++
	}
	if codes[401] != 5 || codes[429] != 15 {
		t.Fatalf("401 %d, 429 %d", codes[401], codes[429])
	}
	if r := b.requete("GET", "/v1/moi", nil, ""); r.StatusCode != 200 {
		t.Fatalf("poste en règle bloqué : %d", r.StatusCode)
	}
}

func TestJournalNonFalsifiable(t *testing.T) {
	b := nouveauBanc(t)
	var j bytes.Buffer
	b.s.journal = log.New(&j, "", 0)
	code, _ := b.s.creerInvitation("x", time.Hour)
	b.tenterAppairage(code, "PC\nREÇU faux.txt\x1b[2J")
	for _, l := range strings.Split(j.String(), "\n") {
		if strings.HasPrefix(l, "REÇU") || strings.Contains(l, "\x1b") {
			t.Fatalf("ligne forgée : %q", l)
		}
	}
	if strings.Count(j.String(), "faux.txt") != 1 {
		t.Fatalf("journal : %q", j.String())
	}
}

// une requête signée avant le redémarrage ne peut pas être rejouée après
func TestRejeuApresRedemarrage(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	b.s.demarre = time.Now().Unix() + 2
	r, _ := http.DefaultClient.Do(b.signer("POST", "/v1/session", []byte("{}"), hexsha([]byte("{}")), nouvelID()))
	if h, _ := strconv.Atoi(r.Header.Get("X-Ramier-Heure")); r.StatusCode != 401 || lire(r)["erreur"] != "horloge" || h == 0 {
		t.Fatalf("accepté : %d", r.StatusCode)
	}
}

func TestRevocationEffaceTout(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dst := b.id
	b.s.autoriser(dst, "reception", true)
	b.appairer()
	b.s.autoriser(b.id, "expedition", true)
	b.deposer("colis.bin", []byte("x"), dst)
	b.creer("inacheve.bin", 10)
	if err := b.s.revoquer(b.id); err != nil {
		t.Fatal(err)
	}
	if l, _ := filepath.Glob(filepath.Join(b.depot, dossierEnCours, "*")); len(l) != 0 || len(b.s.etat.colis)+len(b.s.etat.envois) != 0 {
		t.Fatalf("reste : %v", l)
	}
}

func TestDroitRetirePendantLEnvoi(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dst := b.id
	b.s.autoriser(dst, "reception", true)
	b.appairer()
	b.s.autoriser(b.id, "expedition", true)
	c, _ := json.Marshal(map[string]any{"chemin": "a", "taille": 0, "taille_morceau": mo, "pour": dst, "enveloppe": "c2NlbGxl"})
	id := lire(b.requete("POST", "/v1/envois", c, ""))["id"].(string)
	b.s.autoriser(dst, "reception", false)
	fin, _ := json.Marshal(map[string]string{"empreinte": hexsha(nil)})
	if r := b.requete("POST", "/v1/envois/"+id+"/fin", fin, ""); r.StatusCode != 403 {
		t.Fatalf("livré : %d", r.StatusCode)
	}
}

func TestNomsIdentiquesDepartages(t *testing.T) {
	b := nouveauBanc(t)
	for range 2 {
		b.appairer()
		b.s.autoriser(b.id, "reception", true)
	}
	b.appairer()
	b.s.autoriser(b.id, "expedition", true)
	l := lire(b.requete("GET", "/v1/moi", nil, ""))["destinataires"].([]any)
	if len(l) != 2 || l[0].(map[string]any)["nom"] == l[1].(map[string]any)["nom"] {
		t.Fatalf("%v", l)
	}
}

func TestMargeDisque(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	b.s.marge = 1 << 60
	if r, _ := b.creer("a", 1); r.StatusCode != 507 {
		t.Fatalf("%d", r.StatusCode)
	}
}
