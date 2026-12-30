package main

// Ramier — serveur de dépôt de fichiers.
//
//   ramier serveur                      lance le service (variables RAMIER_*)
//   ramier inviter [libellé] [durée] [droits…]   crée une invitation (défaut 72h).
//        Sans droit : le poste envoie au dépôt. « reception » : il reçoit ce que d'autres
//        lui envoient ; « boite » : il reçoit aussi le dossier RAMIER_BOITE ;
//        « expedition » : il peut envoyer aux postes qui reçoivent.
//   ramier appareils                    liste les appareils appairés
//   ramier revoquer <id>                coupe un appareil
//   ramier envois                       envois en cours
//   ramier droit <id> reception|boite|expedition oui|non
//   ramier boite                        fichiers de la boîte d'envoi : en attente ou récupérés
//
// Les commandes d'administration parlent au service par 127.0.0.1:8081, qui
// n'existe qu'à l'intérieur du conteneur (docker exec).

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	_ "time/tzdata" // fuseau horaire dans l'image vide (TZ=Europe/Paris)
)

// Administration : toujours sur la boucle locale ; seul le port se règle (essais).
var adminAdresse = "127.0.0.1:" + env("RAMIER_PORT_ADMIN", "8081")

func env(nom, defaut string) string {
	if v := os.Getenv(nom); v != "" {
		return v
	}
	return defaut
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage : ramier serveur | inviter [libellé] [durée] [droits…] | appareils | revoquer <id> | envois | droit <id> reception|boite|expedition oui|non | boite")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "serveur":
		lancerServeur()
	case "inviter":
		libelle, duree := "invitation", "72h"
		if len(os.Args) > 2 {
			libelle = os.Args[2]
		}
		if len(os.Args) > 3 {
			duree = os.Args[3]
		}
		droits := ""
		for _, d := range os.Args[min(4, len(os.Args)):] {
			droits += "&droit=" + url.QueryEscape(d)
		}
		var r struct{ Code, Lien string }
		admin("POST", "/admin/inviter?libelle="+url.QueryEscape(libelle)+"&duree="+url.QueryEscape(duree)+droits, &r)
		fmt.Printf("Code d'invitation (usage unique, %s) :\n\n    %s\n\n", duree, r.Code)
		if r.Lien != "" {
			fmt.Printf("À coller tel quel dans l'application :\n\n    %s\n\n", r.Lien)
		}
	case "appareils":
		var l []Appareil
		admin("GET", "/admin/appareils", &l)
		for _, a := range l {
			etat := "actif"
			if a.Revoque {
				etat = "RÉVOQUÉ"
			} else {
				if a.Reception {
					etat += "+réc"
				}
				if a.Boite {
					etat += "+boîte"
				}
				if a.Expedition {
					etat += "+exp"
				}
			}
			fmt.Printf("%s  %-20s  %-20s  appairé %s  vu %s  (%s)\n", a.ID, a.Nom, etat,
				a.Cree.Local().Format("2006-01-02 15:04"), a.VuLe.Local().Format("2006-01-02 15:04"), a.Invitation)
		}
	case "revoquer":
		if len(os.Args) < 3 {
			log.Fatal("revoquer <id>")
		}
		admin("POST", "/admin/revoquer?id="+url.QueryEscape(os.Args[2]), nil)
		fmt.Println("appareil révoqué")
	case "envois":
		var l []map[string]any
		admin("GET", "/admin/envois", &l)
		for _, e := range l {
			fmt.Printf("%v  %v  %v/%v morceaux  %v octets  maj %v\n", e["id"], e["chemin"], e["recus"], e["nb"], e["taille"], e["maj"])
		}
	case "droit":
		if len(os.Args) < 5 || os.Args[4] != "oui" && os.Args[4] != "non" {
			log.Fatal("droit <id> reception|boite|expedition oui|non")
		}
		admin("POST", "/admin/droit?id="+url.QueryEscape(os.Args[2])+"&droit="+url.QueryEscape(os.Args[3])+"&oui="+os.Args[4], nil)
		fmt.Println(os.Args[3], ":", os.Args[4])
	case "boite":
		var l []map[string]string
		admin("GET", "/admin/boite", &l)
		for _, f := range l {
			fmt.Printf("%s  (%s octets)  %s : %s\n", f["chemin"], f["taille"], f["appareil"], f["etat"])
		}
	default:
		log.Fatalf("commande inconnue : %s", os.Args[1])
	}
}

func admin(methode, chemin string, sortie any) {
	req, _ := http.NewRequest(methode, "http://"+adminAdresse+chemin, nil)
	r, err := http.DefaultClient.Do(req)
	if err != nil {
		log.Fatalf("service injoignable : %v", err)
	}
	defer r.Body.Close()
	corps, _ := io.ReadAll(r.Body)
	if r.StatusCode != 200 {
		log.Fatalf("erreur %d : %s", r.StatusCode, corps)
	}
	if sortie != nil {
		if err := json.Unmarshal(corps, sortie); err != nil {
			log.Fatal(err)
		}
	}
}

func lancerServeur() {
	journal := log.New(os.Stdout, "", log.LstdFlags)
	depotChemin := env("RAMIER_DEPOT", "/depot")
	etat, err := ouvrirEtat(env("RAMIER_ETAT", "/etat"))
	if err != nil {
		journal.Fatalf("état : %v", err)
	}
	racine, err := os.OpenRoot(depotChemin)
	if err != nil {
		journal.Fatalf("dépôt %s : %v", depotChemin, err)
	}
	var relais []netip.Prefix
	for _, p := range strings.Fields(strings.ReplaceAll(env("RAMIER_RELAIS", ""), ",", " ")) {
		pr, err := netip.ParsePrefix(p)
		if err != nil {
			journal.Fatalf("RAMIER_RELAIS : %v", err)
		}
		relais = append(relais, pr)
	}
	marge, err := strconv.ParseInt(env("RAMIER_MARGE_GIO", "10"), 10, 32)
	if err != nil || marge < 0 {
		journal.Fatal("RAMIER_MARGE_GIO : nombre entier de Gio attendu")
	}
	cle, err := etat.cleServeur()
	if err != nil {
		journal.Fatalf("clé du serveur : %v", err)
	}
	s := &Serveur{
		cle:   cle,
		marge: marge << 30, demarre: time.Now().Unix(),
		etat: etat, depot: racine, depotChemin: depotChemin, journal: journal,
		nonces:          &nonces{vus: map[string]time.Time{}},
		echecsSignature: nouveauLimiteur(30, 15*time.Minute),
		echecsAppairage: nouveauLimiteur(5, time.Hour),
		appairageGlobal: nouveauLimiteur(30, time.Hour),
		relais:          relais,
	}
	if c := os.Getenv("RAMIER_BOITE"); c != "" {
		if s.boite, err = ouvrirBoite(c, journal); err != nil {
			journal.Fatalf("boîte d'envoi %s : %v", c, err)
		}
		s.boite.Lister() // premier passage : pose la surveillance
	}
	s.menage()
	go func() {
		for range time.Tick(time.Hour) {
			s.menage()
		}
	}()

	public := &http.Server{
		Addr:              env("RAMIER_ECOUTE", ":8080"),
		Handler:           s.Routes(),
		ReadHeaderTimeout: 20 * time.Second,
		ReadTimeout:       0, // fixé par requête (morceaux sur ligne lente)
		WriteTimeout:      0,
		IdleTimeout:       2 * time.Minute,
		MaxHeaderBytes:    16 << 10,
		ErrorLog:          journal,
	}
	go func() {
		journal.Printf("Ramier %s : dépôt %s, écoute %s, %d appareil(s), %d envoi(s) en cours",
			version, depotChemin, public.Addr, len(etat.app), len(etat.envois))
		if err := public.ListenAndServe(); err != http.ErrServerClosed {
			journal.Fatal(err)
		}
	}()
	adm := &http.Server{Addr: adminAdresse, Handler: s.routesAdmin(), ReadHeaderTimeout: 5 * time.Second}
	go adm.ListenAndServe()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	<-sig
	journal.Print("arrêt : on laisse finir les morceaux en cours (60 s max)")
	ctx, fin := context.WithTimeout(context.Background(), 60*time.Second)
	defer fin()
	public.Shutdown(ctx)
	adm.Shutdown(ctx)
}

func (s *Serveur) routesAdmin() http.Handler {
	m := http.NewServeMux()
	m.HandleFunc("POST /admin/inviter", func(w http.ResponseWriter, r *http.Request) {
		d, err := time.ParseDuration(r.URL.Query().Get("duree"))
		if err != nil || d <= 0 || d > 30*24*time.Hour {
			erreur(w, 400, "duree")
			return
		}
		code, err := s.creerInvitation(r.URL.Query().Get("libelle"), d, r.URL.Query()["droit"]...)
		if err != nil {
			erreur(w, 500, err.Error())
			return
		}
		lien := ""
		if u := os.Getenv("RAMIER_URL_PUBLIQUE"); u != "" {
			lien = strings.TrimRight(u, "/") + "/#" + code + "." + empreinteCle(s.cle.PublicKey())
		}
		s.journal.Printf("invitation créée : %s (%s)", r.URL.Query().Get("libelle"), d)
		repondre(w, 200, map[string]string{"Code": code, "Lien": lien})
	})
	m.HandleFunc("GET /admin/appareils", func(w http.ResponseWriter, r *http.Request) {
		repondre(w, 200, s.etat.ListeAppareils())
	})
	m.HandleFunc("POST /admin/revoquer", func(w http.ResponseWriter, r *http.Request) {
		if err := s.revoquer(r.URL.Query().Get("id")); err != nil {
			erreur(w, 404, err.Error())
			return
		}
		s.journal.Printf("appareil %s révoqué", r.URL.Query().Get("id"))
		repondre(w, 200, map[string]bool{"ok": true})
	})
	m.HandleFunc("POST /admin/droit", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if err := s.autoriser(q.Get("id"), q.Get("droit"), q.Get("oui") == "oui"); err != nil {
			erreur(w, 404, err.Error())
			return
		}
		s.journal.Printf("appareil %s, droit %s : %s", q.Get("id"), q.Get("droit"), q.Get("oui"))
		repondre(w, 200, map[string]bool{"ok": true})
	})
	m.HandleFunc("GET /admin/boite", func(w http.ResponseWriter, r *http.Request) {
		repondre(w, 200, s.vueBoite())
	})
	m.HandleFunc("GET /admin/envois", func(w http.ResponseWriter, r *http.Request) {
		s.etat.mu.Lock()
		l := []map[string]any{}
		for _, e := range s.etat.envois {
			l = append(l, map[string]any{"id": e.ID, "chemin": e.Chemin, "taille": e.Taille, "nb": e.NbMorceaux,
				"recus": e.NbMorceaux - len(e.Manquants()), "maj": e.Maj.Local().Format("2006-01-02 15:04")})
		}
		s.etat.mu.Unlock()
		sort.Slice(l, func(i, j int) bool { return fmt.Sprint(l[i]["maj"]) < fmt.Sprint(l[j]["maj"]) })
		repondre(w, 200, l)
	})
	return m
}
