package main

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"
)

// deposer envoie data pour l'appareil `pour` ; rend l'id et le statut de création
func (b *banc) deposer(chemin string, data []byte, pour string) (string, int) {
	corps, _ := json.Marshal(map[string]any{"chemin": chemin, "taille": len(data), "taille_morceau": mo,
		"pour": pour, "enveloppe": "c2NlbGxl"})
	r := b.requete("POST", "/v1/envois", corps, "")
	v := lire(r)
	if r.StatusCode != 201 {
		return "", r.StatusCode
	}
	id := v["id"].(string)
	var h []byte
	for i := 0; i*mo < len(data); i++ {
		m := data[i*mo : min((i+1)*mo, len(data))]
		b.requete("PUT", fmt.Sprintf("/v1/envois/%s/%d", id, i), m, hexsha(m))
		x, _ := hexBrut(hexsha(m))
		h = append(h, x...)
	}
	fin, _ := json.Marshal(map[string]string{"empreinte": hexsha(h)})
	r = b.requete("POST", "/v1/envois/"+id+"/fin", fin, "")
	if v := lire(r); r.StatusCode != 200 || v["colis"] != id {
		b.t.Fatalf("fin : %d %v", r.StatusCode, v)
	}
	return id, 201
}

func TestColis(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	cyr, cyrCle := b.id, b.priv
	b.appairer()
	tiers, tiersCle := b.id, b.priv
	b.appairer()
	moi, moiCle := b.id, b.priv
	b.s.autoriser(cyr, "reception", true)
	b.s.autoriser(tiers, "reception", true)
	data := make([]byte, 9*mo+77)
	rand.Read(data)

	// sans droit d'expédier : ni liste de destinataires, ni envoi
	if l := lire(b.requete("GET", "/v1/moi", nil, ""))["destinataires"].([]any); len(l) != 0 {
		t.Fatalf("destinataires visibles : %v", l)
	}
	if _, st := b.deposer("x.bin", data, cyr); st != 403 {
		t.Fatalf("expédition sans droit : %d", st)
	}
	b.s.autoriser(moi, "expedition", true)
	if l := lire(b.requete("GET", "/v1/moi", nil, ""))["destinataires"].([]any); len(l) != 2 {
		t.Fatalf("destinataires : %v", l)
	}
	if _, st := b.deposer("x.bin", data, "inconnu"); st != 403 {
		t.Fatalf("destinataire inconnu : %d", st)
	}
	id, _ := b.deposer("Photos/film.bin", data, cyr)
	if _, err := os.Stat(filepath.Join(b.depot, "Photos")); err == nil {
		t.Fatal("colis rangé dans le dépôt visible")
	}
	if m := b.boite(); len(m) != 0 {
		t.Fatalf("l'expéditeur voit la boîte : %v", m)
	}
	// un tiers qui peut recevoir ne voit pas le colis d'un autre
	b.id, b.priv = tiers, tiersCle
	if m := b.boite(); len(m) != 0 {
		t.Fatalf("colis visible d'un tiers : %v", m)
	}
	for _, q := range [][2]string{{"GET", "/v1/boite/" + id + "/0"}, {"DELETE", "/v1/colis/" + id}} {
		if r := b.requete(q[0], q[1], nil, ""); r.StatusCode != 404 {
			t.Fatalf("%v par un tiers : %d", q, r.StatusCode)
		}
	}
	b.requete("POST", "/v1/boite/"+id+"/recu", []byte("{}"), "") // sans effet
	// survit au redémarrage et au ménage, puis arrive intact
	b.redemarrer()
	b.s.menage()
	b.id, b.priv = cyr, cyrCle
	if m := b.boite(); m[""] != id {
		t.Fatalf("boîte du destinataire : %v", m)
	}
	var recu []byte
	for n := range 10 {
		c, _ := io.ReadAll(b.requete("GET", fmt.Sprintf("/v1/boite/%s/%d", id, n), nil, "").Body)
		recu = append(recu, c...)
	}
	if !bytes.Equal(recu, data) {
		t.Fatal("contenu différent")
	}
	if r := b.requete("POST", "/v1/boite/"+id+"/recu", []byte("{}"), ""); r.StatusCode != 200 {
		t.Fatalf("accusé : %d", r.StatusCode)
	}
	if len(b.boite()) != 0 {
		t.Fatal("encore proposé")
	}
	if l, _ := filepath.Glob(filepath.Join(b.depot, dossierEnCours, "*")); len(l) != 0 {
		t.Fatalf("reste sur le disque : %v", l)
	}
	// l'expéditeur voit que c'est récupéré ; il peut reprendre un colis qui attend
	b.id, b.priv = moi, moiCle
	l := lire(b.requete("GET", "/v1/colis", nil, ""))["colis"].([]any)
	if len(l) != 1 || l[0].(map[string]any)["recu"].(float64) == 0 {
		t.Fatalf("suivi : %v", l)
	}
	id2, _ := b.deposer("y.bin", data, cyr)
	if r := b.requete("DELETE", "/v1/colis/"+id2, nil, ""); r.StatusCode != 200 {
		t.Fatalf("reprise : %d", r.StatusCode)
	}
	if l, _ := filepath.Glob(filepath.Join(b.depot, dossierEnCours, "*")); len(l) != 0 {
		t.Fatalf("colis repris encore là : %v", l)
	}
}

// coupure entre le renommage et la fin : refaire « fin » aboutit
func TestFinInterrompue(t *testing.T) {
	b := nouveauBanc(t)
	b.appairer()
	cyr := b.id
	b.s.autoriser(cyr, "reception", true)
	b.appairer()
	b.s.autoriser(b.id, "expedition", true)
	data := []byte("bonjour")
	corps, _ := json.Marshal(map[string]any{"chemin": "a", "taille": 7, "taille_morceau": mo, "pour": cyr, "enveloppe": "c2NlbGxl"})
	id := lire(b.requete("POST", "/v1/envois", corps, ""))["id"].(string)
	b.requete("PUT", "/v1/envois/"+id+"/0", data, hexsha(data))
	p := filepath.Join(b.depot, dossierEnCours, id)
	os.Rename(p+".part", p+".colis")
	h, _ := hexBrut(hexsha(data))
	fin, _ := json.Marshal(map[string]string{"empreinte": hexsha(h)})
	if r := b.requete("POST", "/v1/envois/"+id+"/fin", fin, ""); r.StatusCode != 200 {
		t.Fatalf("colis : %d", r.StatusCode)
	}
	// envoi ordinaire dont le fichier partiel a disparu : 410, le client le recrée
	corps, _ = json.Marshal(map[string]any{"chemin": "b", "taille": 7, "taille_morceau": mo})
	id = lire(b.requete("POST", "/v1/envois", corps, ""))["id"].(string)
	b.requete("PUT", "/v1/envois/"+id+"/0", data, hexsha(data))
	os.Remove(filepath.Join(b.depot, dossierEnCours, id+".part"))
	if r := b.requete("POST", "/v1/envois/"+id+"/fin", fin, ""); r.StatusCode != 410 {
		t.Fatalf("partiel disparu : %d", r.StatusCode)
	}
}
