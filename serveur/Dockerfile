# Serveur Ramier : binaire Go statique dans une image VIDE (aucun shell, aucun
# paquet, rien à exploiter en dehors du programme lui-même).
FROM golang:alpine AS construction
WORKDIR /src
COPY go.mod *.go ./
RUN CGO_ENABLED=0 GOFLAGS=-buildvcs=false go vet ./... && \
    CGO_ENABLED=0 GOFLAGS=-buildvcs=false go build -trimpath -ldflags="-s -w" -o /ramier .

FROM scratch
COPY --from=construction /ramier /ramier
USER 1000:100
EXPOSE 8080
ENTRYPOINT ["/ramier"]
CMD ["serveur"]
