package main

import (
	"bytes"
	"crypto/rand"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func (b *banc) avecBoite(recoit bool) string {
	b.t.Helper()
	dir := b.t.TempDir()
	bo, err := ouvrirBoite(dir, log.New(io.Discard, "", 0))
	if err != nil {
		b.t.Fatal(err)
	}
	bo.repos = 0
	b.s.boite = bo
	if recoit {
		if err := b.s.autoriser(b.id, "boite", true); err != nil {
			b.t.Fatal(err)
		}
	}
	return dir
}

func poser(t *testing.T, chemin string, data []byte) {
	t.Helper()
	os.MkdirAll(filepath.Dir(chemin), 0o755)
	if err := os.WriteFile(chemin, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func (b *banc) boite() map[string]string { // chemin → id
	v := lire(b.requete("GET", "/v1/boite", nil, ""))
	m := map[string]string{}
	for _, x := range v["fichiers"].([]any) {
		f := x.(map[string]any)
		m[f["chemin"].(string)] = f["id"].(string)
	}
	return m
}

func (b *banc) attendreBoite(n int) map[string]string { // inotify est asynchrone
	b.t.Helper()
	var m map[string]string
	for range 100 {
		if m = b.boite(); len(m) == n {
			return m
		}
		time.Sleep(20 * time.Millisecond)
	}
	b.t.Fatalf("%d fichiers attendus : %v", n, m)
	return nil
}

func TestBoiteRecuperation(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dir := b.avecBoite(true)
	data := make([]byte, 2*morceauBoite+12345)
	rand.Read(data)
	b.attendreBoite(0)
	poser(t, filepath.Join(dir, "Vacances", "film été.mkv"), data)
	poser(t, filepath.Join(dir, "Thumbs.db"), []byte("x"))
	poser(t, filepath.Join(dir, "vide.txt"), nil)
	os.Symlink("/etc/passwd", filepath.Join(dir, "lien.txt"))
	m := b.attendreBoite(2)
	id := m["Vacances/film été.mkv"]
	var recu []byte
	for n := range 3 {
		r := b.requete("GET", fmt.Sprintf("/v1/boite/%s/%d", id, n), nil, "")
		c, _ := io.ReadAll(r.Body)
		if r.StatusCode != 200 {
			t.Fatalf("morceau %d : %d", n, r.StatusCode)
		}
		recu = append(recu, c...)
	}
	if !bytes.Equal(recu, data) {
		t.Fatal("contenu différent")
	}
	if r := b.requete("GET", "/v1/boite/"+id+"/3", nil, ""); r.StatusCode != 400 {
		t.Fatalf("morceau hors limites : %d", r.StatusCode)
	}
	if r := b.requete("POST", "/v1/boite/"+id+"/recu", []byte("{}"), ""); r.StatusCode != 200 {
		t.Fatalf("accusé : %d", r.StatusCode)
	}
	b.attendreBoite(1)
	j, _ := os.ReadFile(filepath.Join(b.depot, journalAccuses))
	if !strings.Contains(string(j), "film été.mkv") {
		t.Fatalf("journal : %q", j)
	}
	// l'accusé survit au redémarrage du service
	bo := b.s.boite
	b.redemarrer()
	b.s.boite = bo
	b.attendreBoite(1)
	// le même nom avec un nouveau contenu est proposé de nouveau
	poser(t, filepath.Join(dir, "Vacances", "film été.mkv"), []byte("v2"))
	if b.attendreBoite(2)["Vacances/film été.mkv"] == id {
		t.Fatal("même identifiant pour un contenu différent")
	}
	if r := b.requete("GET", "/v1/boite/"+id+"/0", nil, ""); r.StatusCode != 404 {
		t.Fatalf("ancienne version encore servie : %d", r.StatusCode)
	}
}

func TestBoiteCloisonnee(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dir := b.avecBoite(true)
	poser(t, filepath.Join(dir, "a.txt"), []byte("secret"))
	id := b.attendreBoite(1)["a.txt"]
	// un autre appareil, non autorisé : ne voit rien, ne lit rien, n'accuse rien
	b.appairer()
	v := lire(b.requete("GET", "/v1/boite", nil, ""))
	if v["recoit"] != false || len(v["fichiers"].([]any)) != 0 {
		t.Fatalf("liste visible : %v", v)
	}
	if r := b.requete("GET", "/v1/boite/"+id+"/0", nil, ""); r.StatusCode != 404 {
		t.Fatalf("lecture : %d", r.StatusCode)
	}
	if r := b.requete("POST", "/v1/boite/"+id+"/recu", []byte("{}"), ""); r.StatusCode != 404 {
		t.Fatalf("accusé : %d", r.StatusCode)
	}
	// peut recevoir des autres, mais pas ce dossier-là
	b.s.autoriser(b.id, "reception", true)
	if v := lire(b.requete("GET", "/v1/boite", nil, "")); v["recoit"] != true || len(v["fichiers"].([]any)) != 0 {
		t.Fatalf("dossier d'un autre visible : %v", v)
	}
	for _, q := range [][2]string{{"GET", "/0"}, {"POST", "/recu"}} {
		if r := b.requete(q[0], "/v1/boite/"+id+q[1], corpsDe(q[0]), ""); r.StatusCode != 404 {
			t.Fatalf("%v : %d", q, r.StatusCode)
		}
	}
	// sans signature
	if r, _ := b.srv.Client().Get(b.srv.URL + "/v1/boite"); r.StatusCode != 401 {
		t.Fatalf("sans signature : %d", r.StatusCode)
	}
	// autorisé puis révoqué
	b.s.autoriser(b.id, "boite", true)
	b.attendreBoite(1)
	b.s.revoquer(b.id)
	if r := b.requete("GET", "/v1/boite/"+id+"/0", nil, ""); r.StatusCode != 401 {
		t.Fatalf("révoqué : %d", r.StatusCode)
	}
}

func TestBoiteFichierModifieOuEnCopie(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dir := b.avecBoite(true)
	p := filepath.Join(dir, "a.bin")
	poser(t, p, []byte("version 1"))
	id := b.attendreBoite(1)["a.bin"]
	poser(t, p, []byte("version deux")) // sans relire la liste
	if r := b.requete("GET", "/v1/boite/"+id+"/0", nil, ""); r.StatusCode != 410 {
		t.Fatalf("fichier changé servi : %d", r.StatusCode)
	}
	// remplacé par un lien qui sort du dossier : refusé
	os.Remove(p)
	os.Symlink("/etc/passwd", p)
	if r := b.requete("GET", "/v1/boite/"+id+"/0", nil, ""); r.StatusCode != 410 {
		t.Fatalf("lien suivi : %d", r.StatusCode)
	}
	b.attendreBoite(0)
	// un fichier tout juste écrit attend la fin de sa copie, puis apparaît seul
	b.s.boite.repos = 700 * time.Millisecond
	poser(t, filepath.Join(dir, "copie.bin"), []byte("x"))
	time.Sleep(50 * time.Millisecond)
	if m := b.boite(); len(m) != 0 {
		t.Fatalf("proposé trop tôt : %v", m)
	}
	b.attendreBoite(1)
}

// sans changement, interroger la boîte ne relit pas le disque (disques en veille)
func TestBoiteNeRelitPas(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	dir := b.avecBoite(true)
	poser(t, filepath.Join(dir, "a"), []byte("x"))
	b.attendreBoite(1)
	time.Sleep(100 * time.Millisecond)
	b.boite()
	lu := b.s.boite.lu
	for range 5 {
		b.boite()
	}
	if b.s.boite.lu != lu {
		t.Fatal("disque relu sans changement")
	}
}

func corpsDe(methode string) []byte {
	if methode == "POST" {
		return []byte("{}")
	}
	return nil
}
