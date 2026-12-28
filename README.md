# IA-Station

Système d'inférence IA dédié pour **Ubuntu Server 24.04** et **2 × NVIDIA RTX 5090** (64 Go de mémoire graphique au total).

Un modèle open source tourne en local avec **vLLM** ou **SGLang** (au choix, comparés sur votre machine), réparti sur les deux cartes. **Claude** prend le relais dans le cloud quand il le faut. Tout se règle depuis une **console web**.

## Ce qui est installé

| Composant | Rôle |
|---|---|
| Pilote NVIDIA « open » 570+ | Obligatoire pour les RTX 50xx (architecture Blackwell). |
| Docker + NVIDIA Container Toolkit | vLLM tourne dans son image officielle. |
| vLLM | Modèle coupé en deux, une moitié par carte (*tensor parallel* = 2), API compatible OpenAI sur le port 8000 (accessible seulement depuis la machine). |
| SGLang (second moteur) | Même API, même port : choisi dans la console ou par `ia-comparer`, qui mesure les deux moteurs et garde le plus rapide. |
| Mise à jour automatique de vLLM | Suit les versions stables de github.com/vllm-project/vllm, avec test et retour arrière. |
| Console d'administration | `https://<machine>:8443` : état, modèle, performances, optimisations, mises à jour, journaux. |
| Commande `ia` | Assistant en terminal : local par défaut, cloud en renfort. |
| Open WebUI | Interface de discussion : `http://<machine>:3000`. |
| API distante | `https://<machine>/v1`, compatible OpenAI, protégée par clés (passerelle nginx). |
| Statistiques Grafana | `https://<machine>:3001` : débit, latences, requêtes, cartes, système, sur 90 jours. |
| Pare-feu | Console, API, Open WebUI, Grafana et SSH réservés aux réseaux privés ; tout le reste fermé. |
| Alertes | Sur téléphone (ntfy, Telegram) ou par e-mail : panne du moteur d'inférence, carte absente ou trop chaude, disque plein, échecs ; rapport de la semaine le lundi. |
| Routeur local | Une seule adresse (127.0.0.1:8100) pour les modèles et les services : choisit le modèle selon la requête, compte les tokens par clé et applique les quotas. |
| Documents | Embeddings Qwen3 et reranker multilingue, sur le processeur ou, en option, sur les cartes graphiques : recherche dans les fichiers d'Open WebUI et `/v1/embeddings`, `/v1/rerank` dans l'API. |
| Voix (option) | Dictée (Whisper) et lecture à voix haute (Kokoro, voix française) dans Open WebUI et l'API. |
| Images (option) | ComfyUI sur la seconde carte : génération (Z-Image Turbo, Qwen-Image) et retouche (Qwen-Image-Edit) dans Open WebUI. |
| Lecture des documents | Docling : tableaux, colonnes et PDF scannés (OCR en français) lus fidèlement par Open WebUI. |
| Recherche web | SearXNG, moteur local sans pistage : le modèle cite des pages à jour. |
| Outils MCP | Le modèle consulte vos fichiers, agendas et bases de données (lecture seule par défaut), dans Open WebUI et, en option, par l'API. |
| Exécution du code | Bac à sable Jupyter (Python, pandas, graphiques, Excel), sans accès au réseau ni à la machine. |
| Sauvegarde automatique | Chaque nuit, chiffrée, vers un disque USB, un NAS (SMB), un serveur SFTP ou un stockage S3, avec rotation et alerte. |
| Accès à distance | VPN WireGuard : téléphone et portable rejoignent la machine depuis l'extérieur (QR code par appareil). |
| Certificat reconnu (option) | Tailscale ou Let's Encrypt : plus d'avertissement du navigateur pour la console et l'API. |
| Sécurité de la console | Double authentification (code à 6 chiffres) et journal des actions d'administration. |
| Qualité et consommation | Évaluation automatique des réponses en français ; réglage de la limite de puissance des cartes. |
| Deux modèles (option) | Discussion et code, par exemple : un par carte servis en même temps, ou bascule automatique en quelques secondes (mode veille de vLLM). |
| Santé des disques | Lecture SMART toutes les 30 minutes : usure des SSD, réserve, erreurs, température ; alerte dès qu'un disque se dégrade. |
| Adaptation à vos données (LoRA) | Entraîne le modèle sur vos exemples (questions et bonnes réponses, ou vos textes) ; le résultat est servi à côté, sous son propre nom. |
| Diagnostic et réglage automatique | Un rapport complet à envoyer en cas de problème ; un réglage qui essaie les options et garde la plus rapide. |

## Installation

Un seul fichier est nécessaire : **`ia-station-24.04.5.iso`**. Il contient Ubuntu Server 24.04 et tout IA-Station.

1. Vérifiez le téléchargement (facultatif) :
   ```bash
   sha256sum -c ia-station-24.04.5.iso.sha256
   ```
2. Gravez l'ISO sur une clé USB de 8 Go ou plus avec Balena Etcher ou Rufus (mode DD), ou en ligne de commande (remplacez `/dev/sdX` par votre clé) :
   ```bash
   sudo dd if=ia-station-24.04.5.iso of=/dev/sdX bs=4M status=progress oflag=sync
   ```
3. Démarrez le PC sur la clé (UEFI ou BIOS). L'installeur demande seulement :
   - le compte utilisateur (nom et mot de passe) ;
   - le disque, qui sera **effacé** après confirmation.
4. Au premier démarrage, IA-Station s'installe toute seule, avec un redémarrage automatique : environ 30 min, plus le téléchargement du modèle (environ 33 Go).
   - La machine doit être reliée à **Internet**. Sinon, l'écran de connexion le signale et un nouvel essai a lieu au démarrage suivant.
   - La partition système est agrandie à tout le disque.
   - L'écran de connexion affiche l'avancement et l'adresse de la console.
5. Le mot de passe initial de la console se lit avec :
   ```bash
   sudo cat /root/ia-console-mot-de-passe.txt
   ```
   Changez-le ensuite :
   ```bash
   sudo ia-console --definir-mot-de-passe
   ```

### Suivre l'installation

La console web démarre dès les premières minutes de l'installation : `https://<adresse>:8443` (adresse et mot de passe initial affichés sur l'écran de la machine). Le tableau de bord montre l'étape en cours, la fin du journal, le redémarrage pour le pilote NVIDIA puis la reprise. Ensuite, la carte « Moteur » suit le démarrage du modèle phase par phase : chargement en mémoire graphique (avec pourcentage), compilation, cache KV, réglage fin, graphes CUDA ; une erreur (mémoire insuffisante...) y est affichée.

### Modifier IA-Station
Les fichiers sources sont dans l'ISO (dossier `/ia-station`) et, sur la machine installée, dans `/opt/ia-station`. Pour reconstruire l'ISO après une modification, sous Linux ou WSL avec `xorriso`, et à partir de l'ISO officielle d'Ubuntu Server 24.04 (releases.ubuntu.com/24.04) :
```bash
./fabriquer-iso.sh ubuntu-24.04.5-live-server-amd64.iso
```
À chaque modification envoyée sur GitHub, des vérifications automatiques s'exécutent (onglet « Actions » du dépôt) : syntaxe et analyse des scripts, compilation du Python, tableau de bord Grafana, JavaScript de la console, fichiers nécessaires à l'ISO.

## Recette : vérifier que tout fonctionne

À la fin de l'installation, dès que le modèle est chargé, une **recette** vérifie automatiquement la machine de bout en bout. Son résultat s'affiche sur l'écran de connexion. Vous pouvez la relancer à tout moment :
```bash
sudo ia-recette
```
Elle est aussi disponible dans la console : tableau de bord, bouton « Lancer la recette ».

| Domaine | Vérifications |
|---|---|
| Système | Version d'Ubuntu, noyau, espace disque, réserve pour le retour arrière, redémarrage en attente |
| Cartes graphiques | Nombre de cartes, pilote (570 minimum), liaison PCIe (x8 minimum), température, mode persistant, cartes visibles depuis Docker |
| vLLM | Service actif, modèle chargé et conforme à la configuration, réponse complète, streaming, performances |
| Services | Console, passerelle API (refus sans clé, accès avec une clé de test supprimée ensuite, certificat valide), Open WebUI, tâches planifiées, `ia-audit` |

Chaque point est noté OK, ATTENTION, ÉCHEC ou INFO. Les rapports sont conservés dans `/var/lib/ia/recette/`. Options utiles :
- `--rapide` : sans la mesure des performances ;
- `--attendre` : attend que le modèle soit chargé.

## Retour arrière système

Avant chaque mise à jour du **système, du noyau ou du pilote NVIDIA**, IA-Station crée un **point de retour**, y compris quand le noyau ou le pilote sont installés à la main avec `apt`. Ce point de retour est un instantané LVM de la partition système, plus une copie de `/boot` et `/boot/efi`. Si la machine fonctionne moins bien après la mise à jour, il suffit d'un clic dans la console (onglet « Mises à jour », « Revenir à l'état d'avant »), puis d'un redémarrage. La machine retrouve **exactement** son état d'avant : paquets, noyau, pilote, configuration.

Les commandes équivalentes :
```bash
sudo ia-instantane etat
```
```bash
sudo ia-instantane retour
```
puis :
```bash
sudo reboot
```

À savoir :
- **Ce qui est perdu au retour.** Tout ce qui a été écrit depuis le point de retour : modèles téléchargés, conversations, journaux.
- **La réserve de disque.** L'installation garde 10 % du disque libre pour les points de retour (entre 8 et 40 Go).
- **Un seul point de retour à la fois.** Chaque nouvelle mise à jour remplace le précédent.
- **Durée de vie.** Le point de retour est supprimé une fois la mise à jour validée (bouton « Valider la mise à jour »), 7 jours après le premier démarrage sur la mise à jour, ou dès qu'il est rempli à 80 % (il deviendrait inutilisable).
- **Pas de point de retour pour vLLM, Open WebUI et le SDK.** Leurs mises à jour ont leur propre retour arrière et passent avant le point de retour, pour ne pas le remplir.
- **Si la machine ne démarre plus du tout après une mise à jour du noyau.** Choisissez l'ancien noyau dans le menu de démarrage (touche Échap ou Maj au démarrage, « Advanced options »), puis lancez le retour arrière.

Au redémarrage, la remise en état se fait en quelques minutes, en arrière-plan. La machine est utilisable pendant ce temps.

Testé sur une installation réelle de l'ISO :
- **Retour après une mise à jour du noyau.** Installation du noyau 7.0, d'un paquet et d'un fichier témoins, redémarrage sur le nouveau noyau, retour arrière, puis redémarrage. La machine est revenue sur son noyau 6.8 et les trois témoins avaient disparu.
- **Coupure de courant.** Une coupure de courant juste après la demande de retour ne l'empêche pas : il s'effectue au démarrage suivant.

## Sauvegarde de la configuration

Le retour arrière protège d'une mauvaise mise à jour, mais pas d'une panne de disque ni d'une réinstallation. Pour cela, faites une **sauvegarde** : console, onglet « Mises à jour », carte « Sauvegarde de la configuration ».

**Contenu :**
- tous les réglages : modèle et préréglages, console (mot de passe et certificat), clés de l'API, pare-feu, alertes, Grafana ;
- la clé Anthropic de la commande `ia` ;
- les mesures et recettes ;
- les conversations et documents d'Open WebUI (facultatif) ;
- les tableaux et comptes Grafana.

Les modèles n'y sont pas, car ils se retéléchargent, ni l'historique des statistiques. Une sauvegarde pèse donc peu.

**Chiffrement :** AES-256, avec une clé dérivée de votre mot de passe. Le mot de passe n'est conservé nulle part : sans lui, la sauvegarde est illisible, y compris pour vous. Les 10 dernières sauvegardes sont gardées dans `/var/lib/ia/sauvegardes`. **Téléchargez-les** depuis la console pour les garder hors de la machine.

**Restaurer**, sur cette machine ou sur une nouvelle installation :
1. Si la sauvegarde vient d'ailleurs, envoyez le fichier `.sauvegarde` depuis la console.
2. Cliquez sur « Restaurer » et donnez son mot de passe.
3. IA-Station fait d'abord une sauvegarde de l'état actuel, puis restaure tout et réapplique les réglages. Il garde ce qui dépend de la machine : version de vLLM, nombre de cartes, utilisateur. Il refuse un pare-feu qui couperait votre accès.
4. La console redémarre : reconnectez-vous avec le mot de passe de console de la sauvegarde.

En ligne de commande :
```bash
sudo ia-sauvegarde creer
```
```bash
sudo ia-sauvegarde liste
```
```bash
sudo ia-sauvegarde restaurer <fichier>
```

## Sauvegarde automatique

Console, onglet « Mises à jour », carte « Sauvegarde automatique ». Chaque nuit (03 h 15 par défaut), une sauvegarde complète et chiffrée part hors de la machine. Destinations possibles :
- **dossier** : disque USB ou partage déjà monté (le disque du système est refusé) ;
- **NAS ou partage Windows (SMB)** : Synology, QNAP, Windows ;
- **serveur SFTP** ;
- **stockage S3** : Backblaze B2, Wasabi, Scaleway, OVH, Cloudflare R2, Amazon S3. Le bucket est créé s'il manque.

Fonctionnement :
- **rotation** à la destination : une sauvegarde par jour sur 7 jours, une par semaine sur 4 semaines, une par mois sur 6 mois (réglable) ;
- la **taille** de chaque envoi est vérifiée. La dernière sauvegarde reste aussi sur la machine pour une restauration rapide ;
- une **alerte** prévient si la sauvegarde échoue ou si aucune n'a réussi depuis plus d'un jour et demi ;
- « Tester la destination » vérifie l'accès en écriture ; les erreurs sont expliquées en clair : mot de passe refusé, bucket absent, serveur injoignable…
- « Voir les sauvegardes à la destination » permet d'en **rapatrier** une sur la machine, puis de la restaurer comme d'habitude.

Le mot de passe de chiffrement est enregistré sur la machine (lisible par root seulement) pour la sauvegarde de nuit. **Notez-le ailleurs** : il est indispensable pour restaurer sur une nouvelle machine.

```bash
sudo ia-sauvegarde-auto tester
```
```bash
sudo ia-sauvegarde-auto lancer
```
```bash
sudo ia-sauvegarde-auto liste
```

## Matériel et pilotes

Sous Linux, une carte mère comme l'**ASRock X870E Taichi Lite** n'a pas de « pilotes » à installer comme sous Windows. Le noyau, ses firmwares et le microcode du processeur prennent en charge le chipset AMD, l'USB4, le NVMe et le réseau 5 GbE (Realtek RTL8126). IA-Station installe :
- le noyau HWE, plus récent ;
- `linux-firmware` et `amd64-microcode` ;
- les capteurs de la carte (module `nct6775` : températures, ventilateurs) ;
- `fwupd`, pour les micrologiciels des SSD et périphériques ;
- le pilote NVIDIA « open », obligatoire pour les RTX 5090.

**Réseau au premier démarrage.** L'ISO démarre et installe directement le noyau HWE, présent sur la clé USB : le RTL8126 n'est reconnu qu'à partir du noyau 6.9, et le noyau d'origine (6.8) laisserait la machine sans réseau.

Si une machine a été installée avec une ancienne ISO et n'a pas de réseau, installez le noyau HWE depuis la clé d'installation, puis redémarrez. L'installation d'IA-Station reprend alors toute seule :

```bash
sudo mount -o ro /dev/disk/by-label/Ubuntu* /mnt
```
```bash
sudo apt install /mnt/pool/main/l/linux-signed-hwe-*/linux-image-*-generic_*.deb /mnt/pool/main/l/linux-hwe-*/linux-modules-*-generic_*.deb
```
```bash
sudo reboot
```

**À l'installation**, toutes les mises à jour du matériel disponibles sont appliquées : firmwares, microcode, micrologiciels des SSD, pilote NVIDIA le plus récent et noyau HWE.

**Mises à jour ensuite** (console, onglet « Mises à jour », carte « Matériel et pilotes ») : « Tout mettre à jour », ou seulement les éléments cochés. Un point de retour est créé avant chaque mise à jour. La carte permet aussi de redémarrer directement dans le BIOS. Le BIOS se met à jour depuis le BIOS lui-même : onglet Tool, puis **Instant Flash**, ou **Internet Flash**, qui télécharge la dernière version.

**Avant un redémarrage**, IA-Station vérifie que le noyau qui va démarrer a son module NVIDIA, dans la version du pilote (Ubuntu publie parfois le noyau avant le module ; les cartes seraient alors inutilisables). Sinon, le redémarrage depuis la console est bloqué, une alerte part et un bouton installe le module manquant ; chaque mise à jour du système le tente aussi d'elle-même. En terminal : `sudo ia-materiel noyau-gpu`, puis `sudo ia-materiel reparer-noyau`. Un `sudo reboot` tapé à la main n'est pas bloqué.

```bash
sudo ia-materiel etat
```
```bash
sudo ia-materiel verifier
```
```bash
sudo ia-materiel maj tout
```
```bash
sudo ia-materiel maj nvidia firmwares
```

### Santé des disques

Les alertes lisent l'état SMART de chaque disque toutes les 30 minutes. La console l'affiche dans l'onglet « Tableau de bord », carte « Disques ».

| Gravité | Cas |
|---|---|
| Critique | SMART en échec, avertissement critique du SSD, réserve de cellules épuisée, erreurs de lecture ou secteurs réalloués **en hausse** |
| Alerte | Usure du SSD à 90 % ou plus, température au-dessus du seuil |
| Info | Usure à 80 % ou plus, anciennes erreurs stables (une hausse sera signalée) |

Une hausse d'erreurs annonce souvent une panne proche : sauvegardez sans attendre et prévoyez le remplacement du disque.

```bash
sudo ia-disques etat
```
```bash
sudo ia-disques test court
```

## Console web d'administration

Ouvrez `https://<adresse de la machine>:8443`.

Le certificat est auto-signé : le navigateur affiche un avertissement la première fois. Pour changer le mot de passe : onglet « Sécurité & alertes », carte « Mot de passe de la console » (mot de passe actuel demandé ; les autres sessions ouvertes sont fermées). Sur la machine, ou en cas d'oubli :
```bash
sudo ia-console --definir-mot-de-passe
```

| Onglet | Contenu |
|---|---|
| Tableau de bord | Les 2 cartes (mémoire, utilisation, température, consommation), état de vLLM (version, modèle, requêtes, cache KV), système, mises à jour, santé des disques. |
| Modèle & inférence | Profils prêts à l'emploi ou n'importe quel modèle Hugging Face, contexte, cache KV FP8, mémoire réservée, requêtes simultanées, taille des lots, décodage spéculatif. |
| Optimisation | Limite de consommation des cartes, options du noyau, swap, arrêt des services inutiles. |
| Mises à jour | Système Ubuntu, pilote NVIDIA, vLLM, Open WebUI, SDK : une par une ou toutes d'un coup. Réglage de la mise à jour automatique de vLLM. |
| Routage & cloud | Mode réflexion, juge des réponses locales, modèle et effort de Claude, clé API. |
| API distante | Clés d'accès, certificat, exemples d'utilisation. |
| Sécurité & alertes | Pare-feu (réseaux autorisés, API ouverte à Internet), canaux d'alerte, problèmes en cours, dernières alertes. |
| Journaux | vLLM, mises à jour, installation, console. |

**Sécurité de la console :**
- accès en HTTPS avec mot de passe ;
- connexions bloquées après 5 mots de passe faux ;
- cookie de session protégé ;
- seules des actions prédéfinies peuvent être lancées, jamais de commande libre ;
- chaque valeur saisie est vérifiée avant d'être appliquée.

**Changements de modèle et de réglages vLLM :** vLLM redémarre, puis doit charger le modèle et répondre à une question test. Sinon, **l'ancienne configuration est rétablie automatiquement**.

## API distante

Les autres machines du réseau accèdent au modèle par une API **compatible OpenAI** : `https://<machine>/v1`, avec le nom de modèle `local`. Un autre nom de modèle (par exemple `gpt-4o` réglé dans un outil) est envoyé au modèle principal. Avec l'option « deux modèles », le second est accessible sous son propre nom. L'API sert aussi les embeddings (`/v1/embeddings`), le reranking (`/v1/rerank`, format Cohere et Jina) et, si la voix est activée, `/v1/audio/transcriptions` et `/v1/audio/speech`.

**Sécurité :**
- vLLM reste fermé au réseau ;
- une passerelle nginx exige une **clé API** (`Authorization: Bearer <clé>`) ;
- le trafic est chiffré en HTTPS ;
- seules les routes `/v1/*` sont exposées ;
- chaque appel est journalisé avec le nom de la clé.

**Mode d'emploi** (console, onglet « API distante ») :
1. Créez une clé par outil ou par personne (« portable », « n8n »…). La clé ne s'affiche qu'une fois.
2. Téléchargez le certificat `ia-station.crt` et donnez-le à vos clients pour qu'ils acceptent la connexion HTTPS.
3. Révoquez une clé à tout moment : l'effet est immédiat, et les autres clés continuent de fonctionner.

Exemple :
```bash
curl --cacert ia-station.crt https://<machine>/v1/chat/completions \
  -H "Authorization: Bearer <clé>" -H "Content-Type: application/json" \
  -d '{"model": "local", "messages": [{"role": "user", "content": "Bonjour"}]}'
```

**Limites par clé** (à la création, ou à tout moment dans la liste des clés) :
- **requêtes par minute** : sans limite (par défaut), 600, 60 ou 10. Au-delà, l'API répond par une erreur 429 au format OpenAI, que les bibliothèques clientes savent réessayer ;
- **expiration** : jamais, 7 jours, 30 jours, 90 jours ou 1 an. Une clé expirée est désactivée dans l'heure. Un bouton la prolonge de 30 jours ;
- **quotas de tokens** : par jour et par mois (question et réponse comptées). Au-delà, l'API répond 429 `quota_exceeded` jusqu'au jour ou au mois suivant ;
- **utilisation** : requêtes sur 24 heures et sur 30 jours, tokens du jour et du mois, dernière utilisation, requêtes refusées. Grafana trace les requêtes et les tokens de chaque clé et de chaque modèle (partie « API distante »).

Les tokens sont comptés par le routeur local, y compris en streaming. Les appels faits depuis la machine (Open WebUI, `ia`) sont comptés sous le nom `local`, sans quota.

En ligne de commande :
```bash
sudo ia-api cle-creer n8n --limite normale --expire 90 --quota-jour 2000000
```
```bash
sudo ia-api usage
```
```bash
sudo ia-api conso
```

Le streaming fonctionne. Pour les outils qui refusent les certificats auto-signés, un accès HTTP non chiffré (port 8080) peut être activé : réservez-le à un réseau de confiance, car les clés y circulent en clair. Si l'adresse IP de la machine change, régénérez le certificat depuis la console.

En ligne de commande :
```bash
sudo ia-api cles
```
```bash
sudo ia-api cle-creer <nom>
```
```bash
sudo ia-api cle-supprimer <nom>
```

## Statistiques (Grafana)

Ouvrez `https://<adresse de la machine>:3001`, ou cliquez sur « Ouvrir les statistiques » dans la console. Le compte est `admin` ; son mot de passe est affiché dans la console (tableau de bord, carte « Statistiques ») et par :
```bash
sudo ia-stats etat
```

Le tableau de bord « IA-Station » s'ouvre directement, en français, actualisé toutes les 10 secondes :

| Partie | Graphiques |
|---|---|
| Inférence (vLLM) | Tokens générés par seconde, vitesse d'un flux, délai avant le premier token, requêtes en cours et en attente, cache KV, latences (médiane et 95 %), cache de préfixes, taux d'acceptation du décodage spéculatif |
| Cartes graphiques | Température, consommation et limite, utilisation, mémoire, fréquences, ventilateurs, liaison PCIe, pour chaque carte |
| Système | Processeur (utilisation, température), mémoire vive, réseau, disque, durée de fonctionnement |
| IA-Station | Problèmes signalés par les alertes, pare-feu, remplissage du point de retour, dernière mesure de `ia bench` |

**Comment ça marche :**
- **Prometheus** relève toutes les 15 secondes les mesures de vLLM, de la machine (node-exporter) et des cartes (`ia-metriques`, qui lit `nvidia-smi` et fonctionne avec les GeForce) ;
- **historique** : 90 jours, 5 Go au plus, dans `/opt/ia/prometheus` ;
- **accès réseau** : seul Grafana est joignable, en HTTPS (même certificat que la console), et le pare-feu le réserve aux réseaux autorisés ;
- **tableaux personnels** : vous pouvez en créer d'autres dans Grafana ; ils sont conservés lors des mises à jour.

Mise à jour : console, onglet « Mises à jour », carte « Statistiques ». Les statistiques se désactivent depuis la console ou à l'installation (`--sans-stats`) : elles consomment environ 300 Mo de mémoire vive et presque pas de processeur.

## Adresse sur le réseau

La machine répond à son nom sur le réseau local : `https://<nom>.local:8443` (par exemple `https://aistation.local:8443`), depuis Windows, macOS, Linux, iPhone et Android, même si son adresse change (avahi, protocole mDNS).

Pour que la console, l'API et Open WebUI restent toujours à la même adresse, fixez-la dans la console, onglet « Sécurité & alertes », carte « Adresse sur le réseau » (adresse actuelle proposée). Choisissez une adresse hors de la plage distribuée par la box, ou réservez-la dans la box. Après le changement, rouvrez la console à la nouvelle adresse et cliquez sur « Confirmer » : sans confirmation, l'ancien réglage revient tout seul au bout de 5 minutes, donc une erreur ne coupe jamais la machine du réseau pour de bon.

```bash
sudo ia-reseau etat
```
```bash
sudo ia-reseau fixe 192.168.1.50/24 --passerelle 192.168.1.1
```
```bash
sudo ia-reseau confirmer
```

Le réglage est dans `/etc/netplan/90-ia-station.yaml` ; `sudo ia-reseau dhcp` revient à l'adresse donnée par la box.

## Open WebUI

Prêt à l'emploi dès l'installation : branché sur le modèle local (choisi d'office), avec les documents, la recherche web et l'exécution du code. Un compte administrateur est créé à l'installation (`admin@ia-station.local`) ; son mot de passe est affiché dans la console (onglet « Optimisation », carte « Open WebUI ») et dans `/etc/ia/webui-admin`. Changez-le après la première connexion, puis créez les comptes de vos utilisateurs (Administration, Utilisateurs).

Les inscriptions libres sont fermées : personne sur le réseau ne peut se créer un compte. Une case de la console les ouvre, chaque nouveau compte restant alors en attente de validation par l'administrateur.

## Pare-feu

Tous les ports de la machine sont fermés, sauf ceux-ci, ouverts **aux réseaux privés seulement** (box, réseau d'entreprise, VPN de type Tailscale) :

| Port | Service |
|---|---|
| 22 | SSH |
| 8443 | Console d'administration |
| 443 (et 8080 si activé) | API distante |
| 3000 | Open WebUI |
| 3001 | Statistiques Grafana |

vLLM (port 8000) n'est jamais joignable depuis le réseau. Les connexions sortantes ne sont pas filtrées : téléchargement des modèles, mises à jour, cloud.

Réglages dans la console, onglet « Sécurité & alertes » :
- **Réseaux autorisés.** Réseaux privés (recommandé), seulement certaines adresses (par exemple `192.168.1.0/24 203.0.113.7`), ou tout le monde.
- **API accessible depuis n'importe où.** Pour utiliser l'API depuis Internet, avec une redirection de port sur votre box. Elle reste protégée par HTTPS et par clé ; la console, SSH et Open WebUI restent réservés aux réseaux autorisés.

**Protection contre l'enfermement dehors :** un réglage qui bloquerait votre propre adresse est refusé, dans la console comme en ligne de commande, où sont vérifiées les adresses des sessions SSH ouvertes. Les connexions déjà ouvertes ne sont jamais coupées. Depuis la machine elle-même, l'accès reste toujours possible.

En ligne de commande :
```bash
sudo ia-parefeu etat
```
```bash
sudo ia-parefeu desactiver
```

## Certificat HTTPS reconnu

Par défaut, la console et l'API utilisent un certificat créé par la machine, et le navigateur affiche un avertissement. Pour un certificat reconnu par tous les navigateurs : console, onglet « Sécurité & alertes », carte « Certificat HTTPS reconnu ». Deux façons :

| | Tailscale | Let's Encrypt (votre domaine) |
|---|---|---|
| Nom | `machine.votre-reseau.ts.net` | `ia.mon-entreprise.fr` |
| Il faut | un compte Tailscale (gratuit) | un domaine dont le DNS est chez OVH ou Cloudflare |
| Port à ouvrir | aucun | aucun (vérification par le DNS) |
| En plus | accès à distance depuis vos appareils, partout | le nom doit pointer vers la machine (DNS de la box ou du réseau) |

**Tailscale** : dans la console d'administration Tailscale, page DNS, activez « HTTPS Certificates ». Sans clé d'authentification, un lien de connexion s'affiche : ouvrez-le, puis relancez.

**Let's Encrypt** : il faut un accès à la zone DNS.
- OVH : clés « application key », « application secret » et « consumer key », créées sur la page `createToken` de l'API OVH, avec les droits GET, POST, PUT et DELETE sur `/domain/zone/*`.
- Cloudflare : un jeton d'API avec le droit « Zone DNS : modifier ».

Ces accès sont gardés dans `/etc/ia/certbot-ovh.ini` ou `/etc/ia/certbot-cloudflare.ini`, lisibles par root seulement.

Le certificat reconnu sert pour son nom seulement : la console à `https://<nom>:8443` et l'API à `https://<nom>/v1`. L'adresse IP et `<machine>.local` gardent le certificat de la machine. Le renouvellement est automatique ; une alerte part si le certificat expire dans moins de 10 jours.

```bash
sudo ia-certificat etat
```
```bash
sudo ia-certificat tailscale
```
```bash
sudo ia-certificat letsencrypt ia.mon-entreprise.fr --email moi@mon-entreprise.fr --dns ovh
```
```bash
sudo ia-certificat retirer
```

## Accès à distance (VPN)

Console, onglet « Sécurité & alertes », carte « Accès à distance (VPN) ». Le VPN utilise WireGuard. Une seule chose est exposée sur Internet : un port UDP, qui ne répond même pas sans clé.

Mise en place :
1. Indiquez l'adresse publique : un nom DynDNS si l'IP de votre box change, sinon l'adresse est détectée.
2. Activez le VPN, puis redirigez le port UDP (51820) de votre box vers la machine.
3. Ajoutez un appareil, puis scannez son QR code dans l'application WireGuard (Android, iPhone). Pour un ordinateur, téléchargez son fichier.

Une fois connecté, la machine est à l'adresse 10.88.0.1 :
- console : `https://10.88.0.1:8443` ;
- Open WebUI : `http://10.88.0.1:3000` ;
- API : `https://10.88.0.1/v1`.

Les appareils ne voient que la machine, pas le reste de votre réseau, et leur trafic Internet ne passe pas par le VPN. Révoquer un appareil le coupe immédiatement. Les clés sont comprises dans les sauvegardes : après une restauration, les appareils fonctionnent toujours.

```bash
sudo ia-vpn ajouter telephone
```
```bash
sudo ia-vpn liste
```

## Prise en main à distance par Claude

Avec la fonction **Remote Control** de Claude Code, vous ouvrez une session sur la machine depuis claude.ai/code ou depuis l'application Claude (téléphone, ordinateur). Claude lit les journaux, lance les outils d'IA-Station, explique ce qu'il trouve et vous demande confirmation avant chaque action sensible. Ces demandes s'affichent sur votre téléphone.

La machine ouvre elle-même une connexion sortante chiffrée : aucun port n'est ouvert, et le VPN n'est pas nécessaire. Il faut un abonnement claude.ai : Pro, Max, Team ou Enterprise. Pour Team et Enterprise, un propriétaire de l'organisation doit autoriser Remote Control. Une clé d'API ne suffit pas.

Console, onglet « Sécurité & alertes », carte « Prise en main à distance par Claude » :
1. **Installer Claude Code.** Un compte dédié, `claude-ia`, est créé.
2. **Une seule fois, dans un terminal** (ssh), lancez la commande ci-dessous. Elle vous connecte à votre compte claude.ai (une adresse à ouvrir sur un autre appareil, puis un code à coller), puis vous fait accepter Remote Control.
3. **Activer.** « IA-Station <machine> » apparaît dans claude.ai/code et dans l'application Claude, onglet Code.

```bash
sudo ia-claude-distance connecter
```

La connexion au compte claude.ai finit par expirer. La console l'affiche alors en rouge et une alerte part sur vos canaux (voir « Alertes »). Cliquez alors sur **Reconnecter le compte** : ouvrez la page claude.ai proposée, connectez-vous, collez le code. Le service redémarre tout seul si la prise en main était activée. En terminal : `sudo ia-claude-distance connecter`, puis `sudo ia-claude-distance activer`.

**Droits limités** (par défaut) : Claude peut utiliser les outils d'IA-Station (`sudo ia-…`), les journaux, l'état des cartes, des services et des conteneurs, et redémarrer le moteur. Il ne peut jamais modifier ses propres droits, le mot de passe ni la double authentification de la console, ni ajouter une clé SSH ou partager un dossier avec les modèles. Ce mode reste une limite pratique, pas une barrière de sécurité : les outils d'IA-Station agissent en administrateur, et Claude vous demande confirmation avant toute action sensible. Les **droits administrateur** sont à réserver à un dépannage : revenez ensuite aux droits limités. Un fichier `CLAUDE.md` décrit la machine et ses outils à Claude. « Couper » arrête toute prise en main.

## Double authentification et journal des actions

Console, onglet « Sécurité & alertes ».

**Double authentification.** En plus du mot de passe, la console demande un code à 6 chiffres donné par une application d'authentification : Google Authenticator, Microsoft Authenticator, Aegis, 2FAS, Bitwarden… Un code ne sert qu'une fois. Si vous perdez votre téléphone, désactivez-la depuis la machine :

```bash
sudo ia-console --desactiver-2fa
```

**Journal des actions.** Chaque action d'administration est enregistrée : connexion, réglage modifié, clé créée, préréglage appliqué… avec la date, l'adresse du navigateur et le résultat. Les mots de passe, clés et codes n'y figurent jamais. Pour le consulter : onglet « Journaux », « Actions d'administration ».

## SSH

Toujours appliqué :
- connexion directe en `root` interdite ;
- 3 essais par connexion, 30 secondes pour s'identifier ;
- au-delà de 6 nouvelles connexions par minute depuis une même adresse, le pare-feu refuse les suivantes. Cela suffit à décourager les robots qui essaient des mots de passe.

Le plus sûr : **la connexion par clé uniquement** (console, onglet « Sécurité & alertes », carte « SSH ») :
1. Sur votre ordinateur, créez une clé si vous n'en avez pas :
   ```bash
   ssh-keygen -t ed25519
   ```
2. Collez le contenu de `~/.ssh/id_ed25519.pub` dans la console, puis cliquez sur « Autoriser cette clé ».
3. Cochez « Connexion par clé uniquement », puis cliquez sur « Appliquer ».

Pour ne jamais vous enfermer dehors, ce réglage est refusé tant qu'aucune clé n'est autorisée, et la dernière clé ne peut pas être retirée tant qu'il est actif. La console affiche aussi le nombre de tentatives de connexion échouées sur 24 heures.

## Onduleur

Avec un onduleur branché en USB, une coupure de courant n'éteint plus la machine brutalement, en pleine écriture :
1. l'installation détecte l'onduleur toute seule (NUT, Network UPS Tools) ;
2. au passage sur batterie, une alerte vous prévient ;
3. si le courant n'est pas revenu au bout de 5 minutes (réglable, ou « à la batterie faible »), vLLM s'arrête proprement puis la machine s'éteint ;
4. si le courant revient avant, rien ne se passe.

La console (onglet « Sécurité & alertes », carte « Onduleur ») affiche l'état : secteur ou batterie, charge, autonomie, puissance demandée. Grafana garde l'historique (partie « Onduleur »). Les alertes signalent aussi une batterie à remplacer ou une communication perdue avec l'onduleur.

Pour que la machine redémarre seule au retour du courant, réglez le BIOS de la carte mère : « Restore on AC power loss » (ou « AC Back ») sur « Power On ».

Onduleur branché après l'installation : bouton « Détecter un onduleur ». Onduleur réseau (SNMP) ou série :
```bash
sudo ia-onduleur configurer --pilote snmp-ups --port 192.168.1.50
```

Testé avec le simulateur de NUT : une coupure courte n'arrête rien, une coupure longue déclenche l'arrêt propre.

## Alertes

IA-Station vérifie la machine toutes les 2 minutes et vous prévient sur votre téléphone ou par e-mail :

| Problème | Signalé |
|---|---|
| vLLM ne répond plus | après 15 minutes (le chargement d'un modèle n'est pas une panne) |
| Carte graphique absente ou pilote inaccessible | après 3 minutes |
| Carte au-dessus de la température maximale (85 °C par défaut) | si cela dure plus d'une minute et demie |
| Disque presque plein (moins de 10 % libre par défaut) | immédiatement |
| Service d'IA-Station en échec | immédiatement |
| Mise à jour de vLLM ratée | immédiatement |
| Recette avec au moins un échec | immédiatement |
| Mises à jour du noyau ou du pilote en attente | rappel chaque semaine |
| Coupure de courant (machine sur batterie de l'onduleur) | immédiatement, rappel toutes les 10 minutes |
| Onduleur injoignable, ou batterie de l'onduleur à remplacer | après 5 minutes ; rappel chaque semaine pour la batterie |
| Redémarrage nécessaire depuis plus d'un jour | rappel tous les 3 jours |
| Connexion de Claude expirée (si la prise en main à distance est activée) | après 10 minutes, rappel chaque jour ; préavis 3 jours avant quand la date est connue |

Un problème qui dure est rappelé toutes les 6 heures, et son retour à la normale est annoncé.

**Canaux** (console, onglet « Sécurité & alertes » ; plusieurs peuvent fonctionner ensemble) :
- **ntfy**, gratuit, sans compte, prêt en une minute : cliquez sur « Préparer » ; la console crée un sujet secret et affiche un QR code. Installez l'application ntfy (Android ou iPhone), scannez le QR code pour vous abonner, puis cliquez sur « Envoyer un essai ». Le nom du sujet fait office de mot de passe. Un serveur ntfy privé est aussi possible.
- **Webhooks** : voir ci-dessous.
- **Telegram** : créez un robot avec @BotFather, collez son jeton, envoyez-lui un message, puis cliquez sur « Trouver l'identifiant ».
- **E-mail** : serveur d'envoi de votre messagerie (port 587 ou 465), utilisateur, mot de passe, destinataire(s).

Le bouton « Envoyer un essai » vérifie chaque canal. Les jetons et mots de passe sont stockés dans `/etc/ia/alertes.conf`, lisible par root seulement, et ne sont jamais réaffichés.

En ligne de commande :
```bash
sudo ia-alertes tester
```
```bash
sudo ia-alertes envoyer "Titre" "Message"
```

### Rapport de la semaine

Chaque lundi à 8 h, un résumé part sur les mêmes canaux, et vers les webhooks abonnés à `rapport.hebdomadaire`. Il contient :

- les requêtes et les tokens de la semaine, par clé d'API ;
- la disponibilité du moteur et sa pointe en tokens/s ;
- l'énergie consommée par les cartes, et le coût estimé si le prix du kWh est renseigné ;
- les mises à jour faites et celles en attente ;
- la dernière sauvegarde, l'état des disques, l'espace libre ;
- les alertes de la semaine.

La disponibilité et la consommation viennent des statistiques Grafana : elles n'apparaissent que si les statistiques sont activées.

Réglages : console, onglet « Sécurité & alertes », avec les boutons « Aperçu du rapport » et « Envoyer le rapport maintenant ». Les 12 derniers rapports sont gardés dans `/var/lib/ia/rapports`.

```bash
sudo ia-rapport apercu
```
```bash
sudo ia-rapport envoyer
```

## Webhooks

Pour prévenir d'autres applications : automatisations (n8n, Make, Zapier, Home Assistant), messageries d'équipe (Slack, Discord, Mattermost, Google Chat) ou votre propre programme. À régler dans la console, onglet « Sécurité & alertes », carte « Webhooks » : nom, adresse, format, événements. Vingt webhooks au plus ; chacun peut être testé, coupé, supprimé, ou recevoir un nouveau secret.

| Événement | Pour | Quand |
|---|---|---|
| `moteur.pret` | utilisateurs | le modèle est chargé et répond |
| `moteur.arret` | utilisateurs | le modèle ne répond plus |
| `modele.change` | utilisateurs | un autre modèle est mis en service |
| `maintenance.prevue` | utilisateurs | redémarrage de la machine ou du moteur lancé depuis la console |
| `api.quota` | utilisateurs | une clé d'API atteint son quota du jour ou du mois |
| `alerte.nouvelle`, `alerte.retablie` | administrateur | toutes les alertes ci-dessus, et leur retour à la normale |
| `maj.terminee`, `maj.echec` | administrateur | mise à jour de vLLM, du système, du pilote, d'Open WebUI ou des outils |
| `sauvegarde.reussie`, `sauvegarde.echec` | administrateur | sauvegarde automatique |
| `securite.connexion`, `securite.echec_connexion` | administrateur | connexion à la console, mot de passe ou code refusé |
| `api.cle` | administrateur | clé d'API créée, modifiée ou supprimée |
| `reseau.adresse` | administrateur | l'adresse IP de la machine a changé |
| `indexation.terminee` | administrateur | fin de l'indexation de nuit des documents (indexés, en erreur, restants) |
| `installation.terminee` | administrateur | fin de l'installation (réussie ou en échec) |

**Formats** : JSON signé (n8n, Make, Zapier, Home Assistant, programme maison), Slack (aussi Mattermost et Google Chat), Discord.

**JSON** : `POST` avec le corps `{"evenement", "titre", "texte", "gravite", "machine", "date", "livraison", "donnees"}` et les en-têtes `X-IA-Evenement`, `X-IA-Livraison`, `X-IA-Horodatage` et `X-IA-Signature: sha256=<hex>`. La signature est le HMAC-SHA256, avec le secret du webhook, de `horodatage + "." + corps`. Vérifiez-la, et refusez un horodatage de plus de 5 minutes, pour rejeter les faux messages. Le secret n'est affiché qu'une fois, à la création.

```python
import hmac, hashlib
attendu = "sha256=" + hmac.new(SECRET.encode(), f"{horodatage}.{corps}".encode(), hashlib.sha256).hexdigest()
ok = hmac.compare_digest(attendu, entete_signature)
```

Un envoi raté est retenté après 10 secondes puis après une minute ; les envois ne ralentissent jamais la machine. Les 400 derniers envois sont dans `/var/log/ia/webhooks.log` ; la configuration est dans `/etc/ia/webhooks.json`, lisible par root seulement.

En ligne de commande :
```bash
sudo ia-webhooks evenements
```
```bash
sudo ia-webhooks ajouter --nom n8n --url https://n8n.exemple.fr/webhook/ia --evenements 'alerte.*,moteur.*'
```
```bash
sudo ia-webhooks tester
```
```bash
sudo ia-webhooks journal
```

## Profils de modèle (64 Go de mémoire graphique)

Modèles de 2026, tous vérifiés sur huggingface.co (publics, sans restriction d'accès). Les profils démarrent sur vLLM ; SGLang se choisit ensuite (voir « Deux moteurs »).

| Profil | Modèle | Tient sur une carte | Accélération | Pour quoi |
|---|---|---|---|---|
| `rapide` | Qwen 3.6 35B-A3B (MoE, NVFP4) | **oui** | DFlash | Très rapide, adapté à beaucoup de requêtes en parallèle. |
| `equilibre` (défaut) | Qwen 3.8 27B (FP8) | non | DFlash | La meilleure qualité pour deux cartes, mode réflexion, contexte jusqu'à 256k. |
| `equilibre-4bits` | Qwen 3.8 27B (NVFP4, 4 bits natif RTX 50xx) | **oui** | DFlash | Plus rapide ; une copie par carte possible. |
| `qualite` | Gemma 4 31B (NVFP4) | non | — | Multilingue, comprend les images et les documents scannés. |
| `code` | Qwen3 Coder 30B-A3B (FP8) | non | — | Programmation et agents (appels d'outils), contexte 64k. |

Les brouillons DFlash (environ 1 à 4 Go) sont téléchargés avec le profil. Les modèles de plus de 64 Go (Laguna S 2.1, gpt-oss-120b, Nemotron 3 Super) ne tiennent pas sur deux RTX 5090 et ne sont pas proposés.

## Gestion des modèles

Console, onglet « Modèle & inférence », carte « Gestion des modèles » :
- **Place sur le disque** : espace libre et modèles présents, avec leur taille réelle.
- **Catalogue** : 11 modèles de 2026 vérifiés, publics, qui tiennent sur les deux cartes. Généralistes (Qwen 3.8 27B en FP8 et NVFP4), rapides (Qwen 3.6 35B-A3B, Nemotron 3.5 Lightning, gpt-oss-20b), vision (Gemma 4 31B et 26B-A4B), code (Qwen3 Coder) et brouillons DFlash 2. Un modèle sans assez de place est grisé.
- **Autre dépôt Hugging Face** : n'importe quel modèle, en saisissant son nom (Organisation/Modèle).
- **Téléchargement en arrière-plan** : progression, débit, temps restant. Il peut être arrêté, puis repris là où il s'était arrêté. Un seul à la fois ; la console reste utilisable pendant ce temps.
- **Suppression** d'un modèle inutilisé, qui libère réellement la place. Le modèle en service ne peut pas être supprimé.
- **Jeton Hugging Face** pour les modèles à accès restreint (Llama, Gemma d'origine...) : créez-le sur huggingface.co (Settings, Access Tokens, type « Read ») et collez-le dans la console. Il est vérifié auprès de Hugging Face avant d'être enregistré, et le nom du compte est affiché. Il est stocké dans `/etc/ia/vllm.env`, lisible par root seulement, et peut être supprimé.

Avant de télécharger, IA-Station vérifie l'accès au dépôt et la place libre, en gardant 10 Go de marge. Seuls les fichiers utiles à vLLM sont récupérés : pas les doublons « original/ » ni les formats GGUF. Le téléchargement se fait avec la même bibliothèque que vLLM (dans son image), donc vLLM retrouve le modèle tel quel au démarrage.

Une fois téléchargé, le modèle apparaît dans « Modèles installés : préréglages », prêt à être appliqué.

En ligne de commande :
```bash
ia-modeles
```
```bash
sudo ia-modeles telecharger Qwen/Qwen3-14B-FP8
```
```bash
sudo ia-modeles supprimer Qwen/Qwen3-14B-FP8
```

### Disque d'archives USB

Pour libérer de la place sans tout retélécharger plus tard : rangez sur un disque USB (de préférence un SSD USB 3) les modèles dont vous ne vous servez pas. Console, onglet « Modèle & inférence », carte « Disque d'archives (USB) » :

1. **Préparer le disque** (une seule fois) : « Effacer et préparer », puis tapez le code affiché (fin du numéro de série du disque). Tout le disque est effacé et reçoit une partition unique « IA-ARCHIVE » (ext4). Seuls les disques USB non montés sont proposés, jamais celui du système.
2. **Ranger** un modèle : il est copié sur le disque, la copie est vérifiée, puis il est supprimé de la machine. Un modèle en service (ou son brouillon, ou ceux des documents) ne peut pas être rangé.
3. **Ramener** un modèle : il est recopié sur la machine (la copie d'archives est gardée : le ranger de nouveau est alors immédiat), puis on le choisit comme d'habitude.
4. **Éjecter** avant de débrancher le disque. Le disque est reconnu à son étiquette : il peut être rebranché sur un autre port, ou sur une autre station IA-Station.

Une copie interrompue (disque débranché, coupure) reprend là où elle s'était arrêtée. `ia-archive etat`
signale un disque branché sur un port USB 2 (environ 35 Mo/s au lieu de 400 et plus en USB 3).

**Modèles d'images ComfyUI** (souvent plus de 100 Go) : quand les images ComfyUI ne servent pas,
`ranger-images` les copie sur le disque d'archives, vérifie la copie puis les supprime de la machine. À la
prochaine activation des images (`ia-images activer`), chaque modèle est repris sur le disque d'archives
s'il est branché, au lieu d'être retéléchargé.

```bash
sudo ia-archive etat
```
```bash
sudo ia-archive ranger Qwen/Qwen3.8-27B-FP8
```
```bash
sudo ia-archive ramener Qwen/Qwen3.8-27B-FP8
```
```bash
sudo ia-archive ranger-images      # ramener-images pour tout recopier sur la machine
```
```bash
sudo ia-archive ejecter
```

### Studio images (deux cartes)

Pour des images en pleine qualité, le studio sert un modèle d'images avec **vLLM-Omni** sur les deux
cartes à la fois. Qwen-Image 2512 pèse 57 Go en BF16 : il ne tient pas sur une carte de 32 Go, ComfyUI
ne peut donc pas le charger tel quel. **Pendant une séance, le modèle de texte est arrêté** : les
discussions ne répondent plus jusqu'à la fin de la séance.

Console, onglet Modèle, carte « Studio images (2 cartes) » :

1. **Télécharger** : vLLM-Omni (12,2 Go) et le modèle (57,7 Go), sans rien arrêter. S'il manque de la
   place, la carte indique quels modèles ranger sur le disque d'archives USB.
2. **Démarrer la séance** : arrête le modèle de texte (et ComfyUI), lance vLLM-Omni et fait une image
   d'essai. En cas d'échec, tout revient comme avant. Les images se créent ensuite **dans Open WebUI** :
   choisir le modèle « Studio images : … » dans la liste des modèles et décrire l'image ; chaque message
   donne une image, sans modèle de texte. Options dans le message : `--paysage`, `--portrait`,
   `--carre`, `--taille 1664x928`, `--etapes 30`, `--graine 42`, `--negatif "flou, texte"`. Avec le
   modèle de retouche, joindre la photo au message. Les réglages par défaut (étapes, taille) se
   changent dans Administration > Fonctions > Studio images (Valves). Les autres modèles de la liste
   ne répondent pas pendant la séance.
3. **Terminer la séance** : le modèle de texte, ComfyUI et les services des documents reviennent ; le
   modèle « Studio images » disparaît de la liste d'Open WebUI jusqu'à la séance suivante.

Pendant une séance, les graphiques du moteur de texte de Grafana restent vides (moteur arrêté) ; la
rangée « Studio images » montre les images en cours, faites et le temps par image.

Modèles : Qwen-Image 2512 (création) ou Qwen-Image-Edit 2511 (retouche), un à la fois. Modes :
- **Qualité** : le modèle est coupé en deux, une moitié par carte, poids d'origine ;
- **Vitesse** (expérimental) : une copie FP8 par carte, chaque carte calcule une partie de l'image.

Si la mémoire manque, les services des documents (embeddings, reranker) sont arrêtés pendant la séance.
Pendant une séance, les opérations sur le moteur (réglage automatique, mise à jour de vLLM, entraînement)
attendent ; « Redémarrer vLLM » termine la séance. Après un redémarrage de la machine, le texte revient
de lui-même.

En ligne de commande : `sudo ia-studio etat`, `preparer`, `demarrer [--modele NOM] [--mode qualite|vitesse]`,
`arreter`. Options supplémentaires de vLLM-Omni : `IA_STUDIO_ARGS` dans /etc/ia/station.conf ;
`sudo ia-studio options` liste celles de la version installée.

## Préréglages des modèles installés

Pour chaque modèle **déjà téléchargé** sur la machine, IA-Station calcule des réglages adaptés à vos deux cartes. Il lit la configuration du modèle (couches, têtes d'attention, quantification, contexte maximal, MoE, MTP) et la mémoire des cartes, puis en déduit la place prise par les poids, celle qui reste pour le cache KV, et donc le contexte et le nombre de requêtes simultanées possibles.

| Préréglage | Pour | Réglages typiques |
|---|---|---|
| Équilibré | Usage courant | Contexte de 32k, cache en précision d'origine si la place le permet, DFlash, EAGLE-3 ou MTP s'ils existent pour ce modèle |
| Réactivité | Une personne à la fois | Modèle coupé sur les 2 cartes, décodage spéculatif (DFlash, EAGLE-3, MTP, sinon n-gram), 16 requêtes au plus |
| Débit | API, plusieurs utilisateurs | Une copie par carte si le modèle tient dans 32 Go, cache FP8, 256 requêtes, sans décodage spéculatif |
| Long contexte | Gros documents | Le plus long contexte que le modèle et la mémoire permettent (au moins 2 à la fois), cache FP8 |

Chaque préréglage indique combien de requêtes de 4 000 tokens tiennent en mémoire. Les préréglages impossibles ne sont pas proposés ; un modèle trop gros pour les cartes est signalé. Les options d'analyse du raisonnement et d'appel d'outils (API compatible OpenAI) sont ajoutées selon la famille du modèle (Qwen, Gemma, gpt-oss, Llama), avec les noms propres à chaque moteur. Les brouillons DFlash et EAGLE-3 téléchargés sont reconnus automatiquement.

Chaque préréglage existe pour **vLLM et pour SGLang** : un sélecteur « vLLM / SGLang » au-dessus des préréglages choisit le moteur avec lequel il est appliqué.

Dans la console (onglet « Modèle & inférence », carte « Modèles installés ») :
- **un clic applique un préréglage** : vLLM redémarre, et l'ancienne configuration revient toute seule si le modèle ne démarre pas ;
- **« Partir d'un préréglage et l'ajuster à la main »** recopie ses réglages dans le formulaire.

En ligne de commande :
```bash
ia-prereglages
```
```bash
sudo ia-prereglages appliquer <dépôt> <equilibre|reactivite|debit|long> [vllm|sglang]
```

Ce sont des estimations : mesurez ensuite avec « Mesurer les performances » pour comparer.

## Accélérer la génération

Ces réglages se trouvent dans la console, onglet « Modèle & inférence », section « Accélération de la génération ». Chaque changement est testé : si vLLM ne démarre plus, l'ancienne configuration est rétablie automatiquement.

| Réglage | Effet |
|---|---|
| **Répartition** | « Coupé sur les 2 cartes » (par défaut) : pour les modèles qui ne tiennent pas sur une carte. « Une copie par carte » : plus de synchronisation entre les cartes à chaque token, puisque les RTX 5090 n'ont pas de NVLink, et un débit total doublé. Le modèle doit tenir dans 32 Go, par exemple `rapide` ou `equilibre-4bits`. |
| **Décodage spéculatif** | Le résultat est toujours identique. **DFlash** (le plus rapide en 2026) : un brouillon « par blocs » propose 7 tokens d'un coup, que le modèle principal valide en une passe ; activé par les profils Qwen 3.6 et 3.8. **EAGLE-3** : un petit modèle « brouillon » propose plusieurs tokens, d'où un gain d'environ ×1,5 à ×2 pour un utilisateur seul. **n-gram** : utile pour les résumés et corrections d'un texte fourni. **MTP** : uniquement pour les modèles qui intègrent la prédiction multi-tokens. Le gain diminue quand beaucoup de requêtes arrivent en même temps. |
| **Ordonnancement asynchrone** | Le processeur prépare l'étape suivante pendant que les cartes calculent. Actif par défaut depuis vLLM 0.14 ; la console permet de le couper. |
| **Cache KV étendu à la mémoire vive** | Les contextes qui ne tiennent plus dans les cartes sont gardés en mémoire vive au lieu d'être recalculés. Les longues conversations, les documents relus et les débuts de requête communs (instructions système, n8n) répondent bien plus vite. « Automatique » (par défaut) prend la moitié de la mémoire vive, en laissant toujours 24 Go au système : par exemple 64 Go de cache pour 128 Go de mémoire vive. |
| **Profils 4 bits** | Deux fois moins de données lues par token qu'en FP8. |

**Mesurez après chaque changement.** Le bouton « Mesurer les performances » (ou `sudo ia bench`) enregistre le débit pour une requête et pour 16 en parallèle, avec la configuration du moment. La console affiche l'historique et met en évidence le meilleur résultat. La configuration la plus rapide dépend du modèle et de votre usage : un utilisateur seul, ou beaucoup de requêtes.

## Deux moteurs : vLLM et SGLang

vLLM (par défaut) et SGLang servent le même modèle avec la même API (port 8000, nom « local ») : Open WebUI, `ia`, l'API distante, Grafana et les alertes fonctionnent à l'identique avec l'un ou l'autre. Selon le modèle et l'usage, l'un est plus rapide que l'autre : SGLang l'est souvent avec beaucoup de requêtes qui partagent un début commun (agents, n8n), vLLM sur les modèles les plus récents.

- **Console**, onglet « Modèle & inférence » : sélecteur « Moteur » dans les réglages, ou « vLLM / SGLang » au-dessus des préréglages. Chaque changement est testé, avec retour automatique si le moteur ne démarre pas.
- **« Comparer les deux moteurs »** (console, ou `sudo ia-comparer`) : mesure le moteur en service, bascule sur l'autre avec le même préréglage, mesure, puis garde le plus rapide. Plusieurs minutes ; la première fois, l'image de SGLang (environ 15 Go) est téléchargée. Les deux mesures restent dans l'historique, avec le moteur indiqué.

```bash
sudo ia-comparer
```
```bash
sudo ia-comparer --critere paralleles
```

Les réglages communs (contexte, mémoire, cache KV, répartition, décodage spéculatif, cache en mémoire vive) sont traduits pour chaque moteur. Les options avancées propres à chacun : `VLLM_ARGS_SUP` et `SGLANG_ARGS_SUP` dans `/etc/ia/vllm.conf`.

## Deux modèles

Option désactivée par défaut. Elle ajoute un second modèle à côté du principal (`local`), par exemple Qwen3 Coder pour le code. Open WebUI propose les deux modèles, et l'API les accepte par leur nom. Réglage : console, onglet « Modèle & inférence », carte « Deux modèles ». Si l'un des deux ne démarre pas, la configuration à un seul modèle revient toute seule.

Deux façons de faire :

| | Bascule rapide | Une carte chacun |
|---|---|---|
| Cartes | Chaque modèle utilise toutes les cartes | Une carte par modèle |
| Modèles | N'importe lesquels (même 2 × 60 Go) | Chacun doit tenir dans 32 Go (4 bits, MoE) |
| En même temps | Non : un seul est éveillé | Oui |
| Changement | Automatique, en quelques secondes | Aucun |

**Bascule rapide.** Elle repose sur le mode veille de vLLM. Le modèle qui n'est pas demandé garde ses poids en mémoire vive et libère les cartes. Quand une requête demande l'autre modèle, le routeur :

1. attend la fin des réponses en cours ;
2. endort le modèle actif ;
3. réveille l'autre, ce qui prend quelques secondes : les poids repassent de la mémoire vive aux cartes.

Les requêtes arrivées pendant ce temps attendent leur tour, sans erreur. Il faut assez de mémoire vive pour le plus gros des deux modèles, plus 16 Go. Le cache des conversations (préfixes) repart de zéro à chaque bascule. La console affiche le modèle éveillé et la durée de la dernière bascule.

```bash
sudo ia-deux-modeles activer Qwen/Qwen3-Coder-Next-FP8 code 65536 --veille
```
```bash
sudo ia-deux-modeles activer Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8 code
```
```bash
sudo ia-deux-modeles desactiver
```

## Images (ComfyUI)

Option désactivée par défaut. ComfyUI génère et retouche des images sur la seconde carte, directement dans Open WebUI : bouton « Image » sous la zone de saisie, ou une simple demande (« dessine une affiche pour… »). Console, onglet « Modèle & inférence », carte « Images (ComfyUI) ».

Modèles proposés, tous sous licence Apache 2.0 (utilisables commercialement) :

| Modèle | Usage | Taille |
|---|---|---|
| Z-Image Turbo | Rapide (quelques secondes), photo-réaliste, texte dans l'image | 21 Go |
| Qwen-Image 2512 | Le plus précis pour le texte, les affiches, les schémas (environ 30 s) | 30 Go |
| Qwen-Image-Edit 2511 | Retouche d'une image envoyée dans la discussion | 30 Go |

Deux places possibles :

- **Seconde carte entière** (recommandé) : le modèle de texte passe sur la première carte, il doit donc y tenir (32 Go : profils `rapide`, `equilibre-4bits`, modèles MoE en 4 bits). Tous les modèles d'images sont utilisables.
- **Partagée** : le modèle de texte garde les deux cartes mais laisse 14 Go libres sur chacune (`IA_IMAGES_MEMOIRE`), donc moins de contexte. Seul Z-Image Turbo, en version légère, est utilisable.

Si le modèle de texte ne redémarre pas avec la nouvelle place, la configuration d'avant revient toute seule. Incompatible avec « Deux modèles en même temps », qui occupe aussi la seconde carte.

FLUX 3 Image Klein (Black Forest Labs, `flux3-klein`) est aussi proposé, sous licence FLUX Kommunity : usage non commercial seulement. Son dépôt Hugging Face est verrouillé : acceptez la licence sur https://huggingface.co/black-forest-labs/flux-3-image-klein-comfy avec votre compte, enregistrez un jeton de ce compte dans la console, puis `sudo ia-images modele ajouter flux3-klein`. Klein attend une description complète de la scène ; Open WebUI la fait écrire par le modèle de texte avant la génération.

Ming-Image 0.2 Design (inclusionAI, `ming-image`, licence MIT) est spécialisé dans le graphisme : affiches, pages web, cartes, logos et mises en page avec beaucoup de texte. Il demande la seconde carte entière (26 Go) : `sudo ia-images modele ajouter ming-image`.

ComfyUI est construit sur la machine (PyTorch officiel pour CUDA 13 et code de ComfyUI à la version fixée par IA-Station), sans image Docker tierce. Son interface peut être ouverte au réseau local (port 8188) pour composer vos propres chaînes de traitement : elle n'a pas de mot de passe et reste donc limitée aux réseaux autorisés du pare-feu, comme Open WebUI.

```bash
sudo ia-images activer --place carte --modeles z-image-turbo,qwen-image-edit
```
```bash
sudo ia-images etat
```
```bash
sudo ia-images desactiver
```

### Combinaisons de modèles

La console (onglet « Modèle & inférence », carte « Combinaisons de modèles ») propose, pour chaque modèle de texte installé, trois façons d'occuper les deux cartes : texte seul sur les deux cartes, texte sur la première carte et images sur la seconde, ou texte et Z-Image Turbo partageant les cartes. Chaque proposition montre l'occupation prévue de chaque carte (poids, activations, cache KV, documents, images), le contexte et la taille du cache. Les estimations reposent sur les démarrages réels du moteur quand il y en a. Le bouton « Appliquer » enchaîne les réglages nécessaires (préréglage, ComfyUI). Les embeddings et le reranker des documents restent toujours sur les cartes (3 Go chacun : embeddings carte 0, reranker carte 1), y compris avec les images ; s'ils étaient sur le processeur, « Appliquer » les remet d'abord sur les cartes, avec retour automatique au processeur si le moteur ne fonctionne pas avec moins de mémoire.

```bash
sudo ia-combinaisons
```
```bash
sudo ia-combinaisons appliquer qwen3.6-35b-a3b-nvfp4-images
```

## Comptage de personnes (prototype)

Compte les personnes présentes dans une zone avec **une caméra Hikvision** (ou une voie d'enregistreur), pour mesurer la précision avant d'aller plus loin. Un détecteur (RF-DETR, licence Apache 2.0) compte ; le modèle de texte n'intervient pas. Par défaut, tout tourne **sur le processeur** (4 cœurs au plus) : les cartes graphiques et le modèle ne sont pas touchés.

**Dans la console**, onglet « Comptage » : installez le détecteur, enregistrez la caméra, prenez une image et dessinez la zone au sol, puis démarrez. Le nombre de personnes s'actualise toutes les 3 secondes. « Voir l'image » affiche la caméra, actualisée toutes les 3 secondes, avec la tête de chaque personne encadrée (vert : comptée ; gris : hors de la zone) et le nombre de personnes en haut à gauche ; « Télécharger l'image » enregistre l'image affichée. Cette image a aussi sa propre adresse, à ouvrir sur un autre écran : `https://aistation.local:8443/comptage` (même mot de passe que la console). Le même onglet sert à mesurer la précision, à régler le détecteur et à télécharger les mesures (CSV).

**En terminal**, les mêmes étapes :

```bash
sudo ia-comptage construire
```
```bash
sudo ia-comptage camera 192.168.1.64 comptage --canal 101
```
```bash
sudo ia-comptage image
```

Créez de préférence sur la caméra un utilisateur réservé au comptage, limité à la vue en direct. La dernière commande donne l'adresse d'une page de la console où dessiner la zone au sol ; la page affiche ensuite la commande `ia-comptage zone …` à lancer. Puis :

```bash
sudo ia-comptage demarrer
```
```bash
sudo ia-comptage etat
```
```bash
sudo ia-comptage vue comptage.jpg
```

La dernière commande enregistre l'image de comptage. Un détecteur installé avant cette fonction est à réinstaller une fois (`sudo ia-comptage construire`, puis `demarrer`).

**Mesurer la précision** : `sudo ia-comptage echantillonner 100 --toutes 300` enregistre 100 images en un peu plus de 8 heures. `sudo ia-comptage releve` prépare une page pour compter à la main, sans voir le résultat du détecteur. La commande qu'elle affiche (`ia-comptage bilan …`) donne l'erreur moyenne, le biais par affluence et le meilleur seuil. Effacez ensuite les images : `sudo ia-comptage effacer` (sinon, elles le sont après 30 jours).

**Comparer deux détecteurs** : après le bilan, `sudo ia-comptage comparer` (console : « Comparer RF-DETR Large et D-FINE X ») passe les images que vous avez comptées dans RF-DETR Large et D-FINE X (tous deux Apache 2.0), image entière puis découpée en 3 × 3. Le tableau donne l'erreur moyenne, le biais, le seuil et la durée par image de chacun. Le seuil de chaque détecteur est choisi sur les autres images, jamais sur celle qui est jugée. La conclusion ne désigne un gagnant que si l'écart est net ; visez 100 images, à différentes heures. Tout reste sur la station et le comptage en service n'est pas modifié. Calcul sur le processeur (une heure ou plus pour 100 images), ou sur la carte du comptage pendant une bascule (bien plus rapide). Une comparaison interrompue reprend où elle s'était arrêtée si on la relance avec le même matériel. Un détecteur installé avant cette fonction est à réinstaller, et la mesure à refaire ensuite : les images y sont alors gardées aussi en pleine taille, sans contour, jusqu'à « Effacer les images ».

**Réglages** (`sudo ia-comptage regler`) : `--detecteur medium` (RF-DETR Medium, par défaut), `large` (RF-DETR Large) ou `dfine` (D-FINE X, environ 2,5 fois plus de calcul que Large). Chacun note ses détections à sa façon : sans `--seuil`, passer de RF-DETR à D-FINE X, ou l'inverse, remet le seuil conseillé (0,4 pour RF-DETR ; 0,6 pour D-FINE X). `--tuiles 2` découpe l'image pour mieux voir les personnes éloignées (5 fois plus de calcul) ; `--materiel 0` ou `1` utilise une carte graphique, s'il y reste de la mémoire (le moteur de texte en réserve presque toute la place : baissez d'abord sa part).

**Données** : les comptes par minute sont dans `/var/lib/ia/comptage/mesures.csv`. Aucune image n'est gardée en dehors de la mesure : l'image de comptage n'est dessinée que pendant que quelqu'un la regarde, puis effacée (une image téléchargée reste à votre charge). Aucune personne n'est reconnue ni suivie. Informez les personnes filmées et vérifiez vos obligations (RGPD, analyse d'impact). Ne fondez pas une jauge de sécurité réglementaire sur ce comptage.

### Bascule des cartes vers le comptage

Aux heures d'affluence, `ia-bascule` donne les cartes graphiques au comptage, puis remet le modèle de discussion. Le comptage utilise alors un détecteur plus grand (RF-DETR Large, Apache 2.0) sur l'image découpée en 3 × 3, pour mieux voir les personnes éloignées. Hors bascule, il continue sur le processeur. Dans la console : onglet « Comptage », carte « Cartes graphiques pour le comptage ».

```bash
sudo ia-bascule prendre --jusqua 23:30                                   # maintenant, jusqu'à 23:30
```
```bash
sudo ia-bascule rendre                                                   # remettre le modèle tout de suite
```
```bash
sudo ia-bascule configurer --debut 19:00 --fin 23:30 --jours ven,sam
```
```bash
sudo ia-bascule activer                                                  # chaque semaine, à ces heures
```

- **Le modèle de discussion s'arrête** pendant la bascule. Si une clé cloud est configurée, le routeur envoie les questions dans le cloud pendant ce temps. Pour garder une discussion locale : `--modele <dépôt>`, un modèle déjà téléchargé qui tient dans une carte de 32 Go. Il tourne sur la première carte, le comptage sur la dernière.
- **Avant** : la caméra est vérifiée ; si elle ne répond pas, le modèle n'est pas arrêté. **Après** : le modèle revient et doit répondre à une vraie question, sinon une alerte critique part. Son chargement prend plusieurs minutes.
- **Nuit d'indexation** : les deux créneaux ne peuvent pas se chevaucher, l'outil le refuse. Le verrou du moteur est tenu pendant la bascule : studio, réglages et mises à jour attendent ou refusent de démarrer.
- **Panne** : si la bascule échoue ou si son service est tué, tout est remis comme avant. Après un redémarrage de la machine, le modèle revient et le comptage reprend sur le processeur ; la bascule attend le créneau suivant.
- **Choix du détecteur** : `sudo ia-bascule configurer --detecteur dfine` compte avec D-FINE X pendant la bascule, `large` revient à RF-DETR Large (console : même carte, « Détecteur »). Sans `--seuil`, le seuil est celui du comptage ordinaire, ou le seuil conseillé si les deux détecteurs ne sont pas de la même famille.
- **Vidéo décodée sur la carte** (NVDEC, H.264 et H.265), comme la détection. Le conteneur reçoit toutes les cartes mais n'en utilise qu'une : avec une seule des deux, le pilote NVIDIA (depuis la branche 570) refuse de décoder. Si la carte ne sait pas décoder le flux, le processeur prend le relais, et la ligne « Calcul » de la console le dit. Même chose avec `ia-comptage regler --materiel 0` ou `1`.
- **Détecteur installé avant cette version** : réinstallez-le (`sudo ia-comptage construire`), la bascule le demande.
- **Précision** : refaites une mesure pendant une bascule. Le meilleur seuil peut différer entre les deux détecteurs (`sudo ia-bascule configurer --seuil`).

Après une coupure de la caméra, les essais de reconnexion s'espacent jusqu'à 5 minutes : Hikvision verrouille un compte après plusieurs refus.

## Réglage automatique

Le réglage automatique essaie, un par un, plusieurs réglages du modèle en service :
- répartition sur les cartes ;
- décodage spéculatif : aucun, DFlash, EAGLE-3, MTP, n-gram ;
- nombre de tokens proposés ;
- cache KV en précision d'origine ou en FP8.

Il mesure chaque essai avec `ia bench` et garde le plus rapide. Un réglage n'est retenu que s'il fait mieux d'au moins 3 %, la marge de mesure. Le moteur redémarre à chaque essai, ce qui prend 20 à 60 minutes : le mieux est de le planifier pour la nuit. Le critère dépend de votre usage : un utilisateur à la fois, beaucoup de requêtes en parallèle, ou les deux. Le rapport s'affiche dans la console, onglet « Modèle & inférence ».

```bash
sudo ia-regler --planifier 02:30 --critere equilibre
```
```bash
sudo ia-regler --critere un_flux
```
```bash
ia-regler --etat
```

## Adapter le modèle à vos données (LoRA)

Pour que le modèle réponde **à votre façon** : ton, vocabulaire du métier, formats de réponse (fiches, courriers,
JSON), consignes maison. Quelques centaines d'exemples suffisent ; le résultat est un petit « adaptateur »
(quelques centaines de Mo) servi par vLLM **à côté** du modèle, sous son propre nom : pas de second modèle en
mémoire, et « local » reste disponible tel quel. Pour des **connaissances** qui changent (tarifs, procédures,
documents), les documents d'Open WebUI (recherche dans vos fichiers) restent la bonne méthode.

Dans la console, onglet **Modèle & inférence**, carte « Adapter le modèle à vos données » :

1. **Exemples** : envoyez un fichier ou indiquez un chemin sur la machine.
   - `.jsonl` / `.json` : `{"messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}`
     (un message `system` est accepté), ou plus simplement `{"question": "...", "reponse": "..."}` ;
   - `.csv` : colonnes `question` et `reponse` (séparateur virgule, point-virgule ou tabulation) ;
   - `.txt`, `.md`, `.docx`, `.pdf` ou un dossier de ces fichiers : vos textes, découpés en morceaux (style,
     vocabulaire).
2. **Entraînement** : nom de l'adaptateur, jeu de données, époques (2 ou 3), rang (16 recommandé). Le **moteur
   d'inférence est arrêté** pendant l'entraînement (les deux cartes servent à l'entraînement) puis relancé à la fin,
   réussie ou non ; Open WebUI et l'API sont indisponibles pendant ce temps (webhook `maintenance.prevue`, puis
   `lora.termine` ou `lora.echec`). Avancement, perte et temps restant s'affichent dans la carte.
3. **Servir** l'adaptateur : le moteur redémarre avec l'adaptateur (configuration précédente remise s'il ne démarre
   pas). Il apparaît dans Open WebUI sous son nom et l'API l'accepte : `"model": "support"`.

L'entraînement se fait sur la **version d'origine** (BF16) du modèle en service, retrouvée sur Hugging Face
(`Qwen/Qwen3-32B` pour `Qwen/Qwen3-32B-FP8`) et téléchargée la première fois ; au-delà de 16 milliards de paramètres,
elle est chargée en 4 bits (QLoRA) pour tenir sur les deux cartes. Seules les couches de l'attention et des MLP sont
adaptées : c'est ce que vLLM sait appliquer, y compris sur le modèle servi en FP8 ou en 4 bits. Un adaptateur est lié à
son modèle : après un changement de modèle, entraînez-en un nouveau. Durée indicative : de quelques minutes
(quelques centaines d'exemples, modèle de 8 milliards) à quelques heures (milliers d'exemples, 32 milliards).

```bash
sudo ia-lora donnees support /srv/ia/documents/faq.csv     # importe et vérifie les exemples
sudo ia-lora base                                          # modèle d'origine qui sera entraîné
sudo ia-lora entrainer support --donnees support --detache # entraînement en arrière-plan
sudo ia-lora etat                                          # avancement, adaptateurs
sudo ia-lora activer support                               # servi sous le nom « support »
```

Fichiers : `/opt/ia/lora/donnees` (jeux d'exemples), `/opt/ia/lora/adaptateurs` (adaptateurs, inclus dans
`ia-diagnostic`), journal `/var/log/ia/lora.log`.

## Base de données (documents et chiffres)

Désactivée par défaut. PostgreSQL 17 + pgvector, dans une seule base « ia » : le texte des documents y est
rangé en vecteurs (recherche sémantique), les chiffres des fichiers Excel en tables SQL (calculés en
SQL, jamais devinés par le modèle). Socle du RAG ; pourra être déplacée plus tard sur un autre serveur
(copie `pg_dump`, rien à réindexer).

```bash
sudo ia-base activer                 # installe, démarre, crée schémas et comptes
sudo ia-base clients 192.168.1.20    # adresse de n8n (connexion depuis le réseau) ; sans adresse : machine seule
sudo ia-base identifiants            # adresse, port, comptes, mots de passe
sudo ia-base etat                    # taille, tables, dernière copie
```

- Schémas : `finance` (tables Excel), `capex` (projets), `docs` (morceaux de texte + vecteurs),
  `meta` (fiches descriptives des tables, journal des imports). Tables prêtes : `docs.morceaux`,
  `capex.projets`, `meta.fiches`, `meta.journal`.
- Comptes : `ia_ecriture` (n8n, ingestion : crée et remplit les tables) et `ia_lecture` (l'agent :
  lecture seule, requêtes limitées à 15 s). Toute table créée par `ia_ecriture` est lisible par l'agent.
- Vecteurs de 1024 dimensions : Qwen3-Embedding-0.6B, le modèle d'embeddings de la station. Le même
  modèle doit servir à l'ingestion et aux questions ; en changer impose de tout réindexer.
- Accès réseau : seulement les adresses déclarées (`ia-base clients`), connexion chiffrée obligatoire
  (certificat de la console) et mot de passe ; le pare-feu n'ouvre le port 5432 qu'à elles.
  Dans n8n (identifiants « Postgres ») : hôte = adresse de la station, base `ia`, utilisateur
  `ia_ecriture`, SSL « require » (si le certificat de la station est auto-signé : cocher « Ignore SSL issues »).
- Copie de la base chaque nuit à 00:15 (`/var/lib/ia/base`, 7 jours), incluse dans la sauvegarde
  automatique de la station. `sudo ia-base restaurer FICHIER.dump` remet une copie.

### Agent dans Open WebUI

```bash
sudo ia-base agent            # installe (ou met à jour) l'outil et le modèle, puis les essaie
sudo ia-base agent retirer    # les retire
```

- Outil « Base IA (documents et chiffres) », visible par tous les utilisateurs, avec trois fonctions que
  le modèle appelle seul : `recherche_docs` (recherche hybride vecteurs + mots dans `docs.morceaux`,
  classement par le reranker, passages rendus avec leur source), `decrire_base` (tables, colonnes et
  fiches de `meta.fiches`) et `requete_sql` (une requête SELECT, compte `ia_lecture` en lecture seule,
  100 lignes au plus).
- Modèle « Assistant documents » : le modèle de texte de la station avec cet outil branché, l'appel
  d'outils natif et une consigne (citer les sources, ne jamais inventer un chiffre).
  Ce qu'on lui ajoute dans Open WebUI (bases de connaissances existantes, autres outils, image,
  droits d'accès) est gardé quand on relance `sudo ia-base agent` ; seuls la consigne, la description
  et l'outil « Base IA » sont remis.
- Les réglages de l'outil (adresse de la base et de l'API, nombre de passages...) se changent dans
  Open WebUI, Espace de travail > Outils ; relancer `sudo ia-base agent` remet ceux de la station.

## n8n (automatisations)

Désactivé par défaut. n8n sur la station, à côté de la base et des modèles : import des Excel dans la
base, ingestion des documents, alertes.

```bash
sudo ia-n8n activer      # installe et démarre ; puis https://<machine>:5678 : créer le compte propriétaire
sudo ia-n8n etat
sudo ia-n8n maj          # nouvelle version de n8n
```

- n8n tourne sur le réseau de la machine : dans ses identifiants « Postgres », hôte `127.0.0.1`,
  port 5432, base `ia`, utilisateur `ia_ecriture` (mot de passe : `sudo ia-base identifiants`), SSL
  désactivé (connexion locale). Modèles : identifiants « OpenAI » avec l'URL `http://127.0.0.1:8100/v1`
  (routeur de la station) et une clé de l'API de la station.
- Accès à l'éditeur depuis les réseaux autorisés par le pare-feu (port 5678), certificat de la console.
  Adresse des webhooks : celle de la machine (réglable : `IA_N8N_ADRESSE` dans station.conf, puis
  `sudo ia-n8n appliquer`).
- Données dans /opt/ia/n8n ; les identifiants enregistrés dans n8n sont chiffrés avec la clé de
  /etc/ia/n8n.secret. Les deux sont dans la sauvegarde de la station (sans la clé, les identifiants
  d'une sauvegarde sont illisibles).
- Ni statistiques d'usage, ni vérification de version envoyées à n8n.
- Claude (prise en main à distance) peut piloter ce n8n en local : dans n8n, Settings > MCP Access,
  activer l'accès et créer un jeton, puis l'ajouter à Claude Code sur la station (serveur MCP HTTP
  `https://127.0.0.1:5678/...` donné par n8n). Le service de Claude reconnaît le certificat de la station
  (`sudo ia-claude-distance activer`, puis redémarrage du service).

## Mémoire de chaque utilisateur (Open WebUI)

Chaque personne a sa propre mémoire : au fil des conversations, le modèle retient ce qui est utile pour la
suite (poste, service, sites ou bâtiments suivis, projets en cours, préférences de réponse) et s'en sert
dans les conversations suivantes. C'est la mémoire d'Open WebUI (v0.14 et suivantes), réglée par
`ia-memoire` :

- **Personnelle** : chacun ne voit que ses souvenirs, dans Réglages > Personnalisation > Mémoire, où il
  peut les corriger, les supprimer ou couper la mémoire pour lui. On peut aussi dire au modèle « oublie
  que… ».
- **Que du professionnel** : la relecture qui décide quoi retenir passe par le routeur de la station, qui
  y ajoute ses règles : jamais de mot de passe ni de code, de santé, de vie privée, d'opinion, de
  coordonnées bancaires, ni d'information sur d'autres personnes nommées ; pas non plus le contenu des
  documents (déjà dans la base). En cas de doute, rien n'est retenu.
- **Modèles concernés** : « local » et « Assistant documents » (`IA_MEMOIRE_MODELES`) ; coupée pour les
  autres (studio d'images...). Relecture après chaque question (`IA_MEMOIRE_INTERVALLE`), en tâche de fond.
- **En service par défaut** (`IA_MEMOIRE="oui"`). Informer les utilisateurs (RGPD) : note d'usage interne.

```
sudo ia-memoire etat                       # réglages, modèles, nombre de souvenirs par personne
sudo ia-memoire desactiver | activer       # arrêt : plus de rappel ni de nouveaux souvenirs (gardés)
sudo ia-memoire oublier jdupont@exemple.fr        # montre ce qui serait effacé
sudo ia-memoire oublier jdupont@exemple.fr --oui  # efface tous ses souvenirs (départ d'une personne)
```

L'administrateur ne lit pas les souvenirs des autres : il peut seulement les compter et les effacer.

## Documents (recherche dans vos fichiers)

Activé par défaut. Deux services tournent sur le processeur, sans prendre de mémoire graphique au modèle, pour environ 5 Go de mémoire vive :
- les embeddings **Qwen3-Embedding-0.6B** ;
- le reranker **bge-reranker-v2-m3**, multilingue.

Open WebUI est réglé tout seul pour s'en servir, avec la recherche hybride (sens et mots-clés). Les passages retrouvés dans vos PDF et bases de connaissances sont bien plus pertinents qu'avec son modèle intégré, surtout en français. Après l'activation, réindexez les bases de connaissances existantes : Open WebUI, Administration, Documents.

L'API distante propose les mêmes services, par exemple pour n8n : `/v1/embeddings` et `/v1/rerank`.

### Sur les cartes graphiques (indexation de gros volumes)

Sur le processeur, les embeddings suffisent pour Open WebUI, mais indexer des milliers de fichiers prend des jours.
L'option « … sur les cartes graphiques » (console, onglet des services, ou `IA_RAG_GPU` dans `station.conf`) les
fait passer sur les cartes : les embeddings sur la première, le reranker sur la seconde.

- **Mêmes modèles, mêmes noms, mêmes adresses** (ports 8002 et 8003, routeur inchangé) : un index déjà construit
  reste valable, sans réindexation. Les vecteurs sont calculés en float16 sur les cartes au lieu de float32, avec
  des écarts négligeables pour la recherche.
- **Mémoire graphique** : le modèle de texte cède **3 Go par carte** (le double avec une seule carte), soit un peu
  moins de contexte gardé en mémoire graphique. Réglable par `IA_RAG_GPU_GO` dans `station.conf`. La part de
  mémoire réglée dans la console ne change pas : la réserve est retirée au lancement du moteur, quel que soit le
  mode (deux modèles, images).
- **Sans risque** : le moteur est redémarré et vérifié. S'il ne répond plus, ou si les services ne démarrent pas
  sur les cartes, tout revient comme avant, sur le processeur.
- **Image** choisie selon les cartes : `text-embeddings-inference:120-1.9` pour les RTX 5090 (Blackwell). Pour
  en imposer une autre, réglez `IA_IMAGE_TEI_GPU`.

Mettez l'indexation en pause pendant la bascule : le modèle est indisponible quelques minutes.

```bash
sudo ia-services rag-gpu oui   # sur les cartes graphiques
sudo ia-services rag-gpu non   # retour au processeur
sudo ia-services etat          # où tourne chaque service
```

**Docling sur une carte** (lecture des PDF, tableaux et scans bien plus rapide, surtout pour indexer beaucoup
de documents) : il rejoint le reranker sur la seconde carte (`docling-serve-cu128`), un document à la fois.
Il faut que les documents soient déjà sur les cartes. La part des documents passe de 3 à 5 Go par carte :
le moteur est redémarré et vérifié, et Docling revient sur le processeur s'il ne démarre pas sur la carte.
Pendant une séance du studio d'images, Docling est mis en pause s'il est sur une carte. Choix par défaut des
nouvelles installations ; console : case « … sur une carte graphique » sous « Lecture fine des documents ».

```bash
sudo ia-services docling-gpu oui   # Docling sur la seconde carte
sudo ia-services docling-gpu non   # retour au processeur (le moteur reprend 2 Go par carte)
```

### Nuit d'indexation (Atlas) : les cartes réservées aux documents

`ia-nuit` donne chaque nuit les deux cartes à l'indexation des documents d'Atlas (base de connaissances du Palm Beach). Pendant ce créneau, il n'y a **pas de service de discussion** : Open WebUI et l'API restent joignables, mais le modèle est réglé pour le débit de l'indexation.

```bash
sudo ia-nuit activer                       # chaque nuit, 00:30 → 06:30
sudo ia-nuit configurer --fin 03:00        # plus tard, quand le gros chargement est passé
sudo ia-nuit etat                          # nuit en cours, dernière nuit, modèle de nuit prêt ou non
sudo ia-nuit retablir                      # remettre le modèle de jour tout de suite
```

- **Modèle de nuit** : par défaut le modèle de jour (Qwen 4, avec son image), réglé pour le débit : 64 requêtes en même temps (`--sequences`), sans décodage spéculatif ni cache en mémoire vive. Toujours servi sur le port 8000 sous le nom « local » : Atlas passe par l'API distante comme le jour. `--modele <dépôt>` sert un autre modèle la nuit, et `--repartition dp` une copie par carte, si le modèle tient dans 32 Go.
- **Toute la nuit, un seul processus** (service `ia-nuit`) tient le verrou du moteur. Le réglage automatique, la comparaison, le studio, les images et LoRA attendent. La mise à jour de vLLM de 04:00 est reportée, puis lancée juste après le retour du modèle de jour.
- **Au matin** : le modèle de jour est remis et doit répondre à une vraie question. Sinon, une alerte critique part. Un filet de sécurité arrête la nuit 15 minutes après l'heure de fin, si elle tourne encore.
- **Sûreté** : la bascule passe par des fichiers de `/run`. Si la machine redémarre en pleine nuit, le modèle de jour revient de lui-même.
- **Avec `ia-indexation`** : pendant la nuit d'indexation, elle n'arrête plus le modèle et lit ses documents sur le processeur. Ne lui confiez pas le dossier du Palm Beach : Atlas l'indexe.
- Côté Atlas, le créneau de nuit doit être le même : `PBKB_NIGHT_START=00:30` et `PBKB_NIGHT_END=06:30`.

### Indexation de nuit d'un dossier Nextcloud

`ia-indexation` lit chaque nuit un dossier Nextcloud (WebDAV, compte en lecture seule) et range ses documents
dans la base (`docs.morceaux`), où l'agent « Assistant documents » d'Open WebUI les retrouve. Rien n'est copié
sur la station : chaque fichier est téléchargé dans un dossier temporaire, lu, puis effacé.

- **Fenêtre de nuit** (00:30 à 02:00 par défaut) : le modèle de texte est mis en pause, Docling prend la
  seconde carte entière (OCR des scans, tableaux), les embeddings restent sur la première. À 01:48 au plus tard
  la passe s'arrête proprement, Docling est supprimé, le modèle redémarre et sa réponse est vérifiée (alerte
  sinon). Ce qui reste est repris la nuit suivante. **Quatre fichiers sont traités en même temps**
  (quatre travailleurs Docling sur la carte) : pendant qu'un fichier se télécharge ou s'écrit dans la base,
  les autres occupent la carte. Réglable par `IA_INDEXATION_PARALLELE` (1 à 8) dans `station.conf`.
- **Si Docling s'arrête** en pleine passe (gros plans en mémoire) : plus aucun fichier n'est engagé, ceux en
  cours se terminent, Docling est relancé (cinq fois au plus par nuit), puis les fichiers qui étaient en
  cours sont relus un par un. Seul celui qui fait encore tomber Docling est noté en erreur ; les autres ne
  perdent pas d'essai.
- **Pas de pause** pendant une séance du studio d'images, en mode deux modèles ou avec ComfyUI : Docling
  travaille alors sur le processeur, sans toucher au modèle.
- **Seulement ce qui change** : un fichier nouveau ou modifié (empreinte Nextcloud) est réindexé, un fichier
  supprimé sur Nextcloud disparaît de la base, un fichier en erreur est retenté trois fois. Les plus petits
  d'abord, pour avancer le plus possible chaque nuit.
- **Pris en compte** : PDF (scans compris), Word, Excel, PowerPoint, texte, images contenant du texte, archives
  zip (ouvertes dans un dossier temporaire, 4 Go et 3000 fichiers au plus). Les anciens formats Office
  (`.doc`, `.xls`, `.ppt`) et OpenDocument sont d'abord convertis par LibreOffice (sans interface). Un fichier
  vide (0 octet) est noté « vide » sans être lu. Ignorés : plans DWG, vidéos.
- **Suivi** : `sudo ia-indexation etat`, table `docs.fichiers` (statut de chaque fichier), `meta.journal`,
  webhook `indexation.terminee`.
- **Rapport quotidien par e-mail** (7 h 40) : documents dans la base (fichiers, pages, morceaux, par
  rubrique), reste à indexer, passe de la nuit, documents ajoutés en 24 heures, fichiers en erreur. Console,
  onglet « Sécurité & alertes », case « Envoyer le rapport quotidien des documents », avec un aperçu et un
  envoi immédiat ; mêmes réglages d'e-mail que les alertes, destinataires propres possibles
  (`IA_RAPPORT_RAG`, `IA_RAPPORT_RAG_A` dans `/etc/ia/alertes.conf`). Les 31 derniers sont gardés dans
  `/var/lib/ia/indexation/rapports`. Les alertes ignorent l'arrêt voulu du modèle pendant la nuit.

```bash
sudo ia-indexation configurer --url https://nextcloud.exemple.fr --compte svc-lecture --dossier "Documents"
sudo ia-indexation mot-de-passe < fichier-du-mot-de-passe   # mot de passe d'application Nextcloud
sudo ia-indexation inventaire        # ce qui sera indexé, sans rien changer
sudo ia-indexation lancer --fichiers 20   # essai de jour, sur le processeur, modèle en service
sudo ia-indexation retenter          # fichiers en erreur retentés à la prochaine passe
sudo ia-indexation rapport apercu    # rapport des documents (envoyer : par e-mail)
sudo ia-indexation activer           # chaque nuit (télécharge une fois l'image Docling pour carte)
```

## Qualité des réponses

La mesure des performances dit si le modèle est rapide, pas s'il répond bien. L'évaluation pose une trentaine de questions types en français et les corrige automatiquement :

| Domaine | Ce qui est vérifié |
|---|---|
| Faits | Connaissances générales simples |
| Calcul | TVA, pourcentages, dates, petit problème |
| Consignes | Répondre en un mot, OUI/NON, exactement trois puces, dix mots au plus |
| Extraction | Rendre un JSON exact à partir d'une facture, d'un courriel, d'un contact |
| Appels d'outils | Choisir la bonne fonction avec les bons arguments (agents, n8n) |
| Code | Fonctions Python vérifiées par des tests, **exécutées dans le bac à sable isolé** |
| Long document | Retrouver un code caché dans un règlement de 60 articles |

Chaque résultat est gardé avec la configuration du moment : modèle, moteur, décodage spéculatif. Vous pouvez ainsi comparer deux modèles, ou vérifier qu'un modèle 4 bits, DFlash ou une mise à jour ne dégradent pas les réponses. Console : onglet « Modèle & inférence », carte « Qualité des réponses », avec le détail des questions ratées.

```bash
ia-evaluer
```
```bash
ia-evaluer --historique
```

## Consommation des cartes

Une RTX 5090 consomme jusqu'à 575 W. Au-delà d'un certain point, chaque watt supplémentaire n'apporte presque plus de vitesse. Le réglage de la consommation essaie plusieurs limites (575, 525, 475 W…). Il mesure la vitesse et la puissance réellement consommée à chaque palier, puis garde la limite la plus basse qui reste à 5 % de la vitesse maximale (2, 5 ou 10 %, au choix). Il ne redémarre pas le moteur et prend quelques minutes. La limite retenue est réappliquée à chaque démarrage.

```bash
sudo ia-regler --energie --perte 5
```

## Lecture des documents, recherche web et exécution du code

Activés par défaut. Ils se règlent dans la console, onglet « Optimisation », carte « Documents, recherche, code et voix ». Open WebUI est réglé tout seul.

- **Lecture des documents (Docling)** : PDF, Word, PowerPoint et images sont convertis en texte structuré, avec les titres, les colonnes et les tableaux. Les PDF scannés passent par la reconnaissance de texte (français, puis anglais). Les réponses sur vos documents s'appuient ainsi sur un texte fidèle et non sur une extraction approximative. Le tout tourne sur le processeur.
- **Recherche web (SearXNG)** : un moteur de recherche installé sur la machine, sans compte ni pistage. Dans une conversation d'Open WebUI, le bouton « Recherche web » permet au modèle de chercher puis de citer ses sources. Seules les questions de recherche sortent de la machine, vers les moteurs publics.
- **Exécution du code** : le bouton « Interpréteur de code » d'Open WebUI permet au modèle d'écrire puis d'exécuter du Python (calculs, pandas, graphiques, fichiers Excel). Le code tourne dans un conteneur Jupyter **isolé** :
  - aucun accès à Internet, au réseau local ni à la machine ;
  - un réseau sans sortie, plus des règles nftables qui refusent toute connexion lancée depuis le conteneur ;
  - limité en mémoire et en processus, sans privilèges.

```bash
sudo ia-services etat
```

## Outils pour les modèles (MCP)

Le modèle peut consulter vos fichiers, vos agendas et vos bases de données pour répondre, grâce au protocole MCP. Activé par défaut avec un seul dossier partagé, en lecture seule : `/srv/ia/documents`. Les sources se règlent dans la console, onglet « Optimisation », carte « Outils pour les modèles (MCP) ».

Dans Open WebUI, ouvrez le bouton « + » sous la zone de saisie, puis « Outils », et cochez « IA-Station ». Le modèle choisit lui-même l'outil à appeler, par exemple « cherche le devis Dupont dans les factures » ou « qu'ai-je mardi ? ». Les modèles récents (Qwen 3.x, Gemma 4, gpt-oss) s'en servent bien.

| Source | Outils proposés au modèle | Accès |
|---|---|---|
| Dossier de la machine | lister, lire (texte, PDF, Word, Excel), chercher par nom ou par contenu | lecture seule, ou lecture et écriture si vous le cochez (jamais de suppression) |
| Agenda (adresse iCal secrète : Google, Outlook, Nextcloud…) | événements entre deux dates, récurrences comprises | lecture seule |
| Base de données (SQLite, PostgreSQL, MySQL/MariaDB) | tables et colonnes, requêtes SQL (200 lignes au plus) | lecture seule, garantie par la base elle-même |
| Autre serveur MCP (HTTP) | ses propres outils | proposé tel quel dans Open WebUI |

Les protections :
- Le service tourne dans un conteneur `ia-mcp` (127.0.0.1:8300) et n'a accès qu'aux dossiers déclarés. Ceux-ci sont montés en lecture seule, sauf si vous cochez l'écriture.
- Le conteneur a un système de fichiers en lecture seule, aucun privilège superflu et un jeton exigé à chaque appel.
- Un lien symbolique ne permet pas de sortir d'un dossier partagé.
- Les bases sont ouvertes en session de lecture seule (SQLite en mode lecture). Une seule requête est acceptée par appel. Un compte de base en lecture seule reste conseillé.
- Les adresses d'agenda, les mots de passe des bases et les jetons restent dans `/etc/ia/mcp.json` (lisible par root seulement). La console, le diagnostic et le journal des actions ne les affichent jamais.

**Depuis l'API distante (option)** : cochez « Les proposer aussi par l'API distante ». Les clients MCP comme Claude Desktop, Cursor, VS Code ou n8n se branchent alors sur `https://<machine>/mcp`, avec une clé d'API dans l'en-tête `Authorization: Bearer <clé>`. La clé est la même que pour `/v1`, et la révoquer coupe aussi l'accès aux outils.

```bash
sudo ia-mcp etat
```
```bash
sudo ia-mcp ajouter dossier factures /srv/partage/factures
```
```bash
sudo ia-mcp ajouter base ventes postgresql://lecteur:motdepasse@localhost/ventes
```
```bash
sudo ia-mcp appliquer
```
```bash
sudo ia-mcp tester
```

## Voix

Option désactivée par défaut, à activer dans la console, onglet « Optimisation », carte « Documents et voix ». Elle utilise environ 3 Go de mémoire vive :
- **dictée** avec Whisper large-v3-turbo ;
- **lecture à voix haute** avec Kokoro et une voix française.

Les deux sont branchées sur le micro et le haut-parleur d'Open WebUI. Dans l'API, ce sont `/v1/audio/transcriptions` (modèle `whisper-1` accepté) et `/v1/audio/speech` (`tts-1`).

```bash
sudo ia-services etat
```
```bash
sudo ia-services appliquer
```

## Rapport de diagnostic

En cas de problème, créez un rapport : console, onglet « Journaux », bouton « Créer un rapport ». Téléchargez-le, puis envoyez-le. Il contient :
- la machine ;
- les cartes : pilote, liaisons PCIe, erreurs Xid ;
- le moteur : réglages, version, modèle servi, mesures ;
- les services, les journaux, le pare-feu et les mises à jour ;
- une recette rapide.

Les mots de passe, clés d'API, jetons Hugging Face et jetons d'alerte sont masqués.

```bash
sudo ia-diagnostic
```

## Optimisations

### Noyau et pilote
- **Noyau HWE** (le plus récent proposé par Ubuntu 24.04) : meilleur support des processeurs, cartes mères et du PCIe 5 récents. Pour garder le noyau d'origine : `--noyau-standard`.
- **Pilote NVIDIA « open »** de la branche la plus récente, avec des **modules précompilés et signés par Canonical** : rien à compiler, compatibles Secure Boot, toujours alignés sur le noyau. Si ces modules n'existent pas, l'installation passe par DKMS et prévient si le Secure Boot risque de bloquer le pilote.

### Toujours actives
- Profil **tuned `accelerator-performance`**, conçu pour les GPU : processeur à fréquence maximale, états de veille profonds interdits (latence réduite), réglages mémoire et disque.
- Cartes graphiques en mode persistant.
- Swappiness minimale, pas de rééquilibrage NUMA.
- Réseau réglé pour beaucoup de clients en streaming : BBR, files d'attente élargies, pas de ralentissement après une pause.
- Démarrage rapide : menu de démarrage d'1 s, pas d'attente de 2 minutes quand une interface réseau est débranchée.
- Journaux Docker et système limités en taille.
- Noyau, pilote NVIDIA et Docker exclus des mises à jour automatiques d'Ubuntu. Une mise à jour du pilote sans redémarrage casse vLLM, et un noyau installé la nuit sans ses modules NVIDIA laisserait la machine sans cartes au redémarrage suivant. Ils s'installent depuis la console, avec un point de retour ; une alerte prévient quand il y en a en attente. Les autres correctifs de sécurité s'installent seuls chaque nuit.

### Réglables depuis la console (onglet « Optimisation »)

| Réglage | Par défaut | Effet |
|---|---|---|
| Options du noyau | activées | `pcie_aspm=off` (bus PCIe jamais en veille), `iommu=pt` (transferts plus rapides entre les cartes, qui passent par la mémoire de l'ordinateur), `nmi_watchdog=0` (moins d'interruptions). |
| Profil tuned | `accelerator-performance` | Autres choix : débit maximal, latence minimale, aucun. |
| Protections Spectre/Meltdown | conservées | `mitigations=off` donne quelques % de processeur en plus. À réserver à une machine dédiée sur un réseau de confiance. |
| Swap | désactivé | Évite les pauses dues à la pagination. |
| Services inutiles | arrêtés | snapd, ModemManager, multipathd, iSCSI, LXD, apport, rsyslog, sysstat, notifications de mise à jour, man-db, fwupd, packagekit, udisks2, cloud-init après l'installation. |
| Limite de consommation | valeur d'usine | Vers 450 W par carte, une RTX 5090 garde l'essentiel de ses performances en chauffant bien moins. |

### Côté vLLM
- Cache des préfixes et lots de 8192 tokens.
- Réglages NCCL pour cartes sans NVLink.
- Mémoire verrouillable illimitée pour les tampons de CUDA et NCCL.
- **Caches de compilation conservés** (torch.compile, Triton, FlashInfer) : les redémarrages sont bien plus rapides.
- En option : cache KV en FP8, décodage spéculatif n-gram, nombre de requêtes simultanées.

### Vérifier que seuls les services utiles tournent
```bash
sudo ia-audit
```
La même vérification est disponible dans la console : onglet « Optimisation », bouton « Vérifier les services ».

L'outil classe tout ce qui est actif (services, tâches périodiques, sockets, ports ouverts, conteneurs) en trois catégories :
- socle système indispensable ;
- IA-Station ;
- « à vérifier ».

Il répond « CONFORME » quand il ne reste que les deux premières.

Résultat mesuré sur une installation réelle de l'ISO, avec optimisations, puis après redémarrage :
- 15 services, 6 tâches périodiques et 7 sockets, contre 20, 17 et 11 sur Ubuntu Server de base ;
- seul SSH est ouvert sur le réseau, en plus de l'API et de la console une fois celles-ci installées.

### Diagnostic
Le tableau de bord affiche la **liaison PCIe** de chaque carte. Une carte branchée en x4 ou moins est signalée en rouge, car elle ralentit nettement le partage du modèle entre les deux cartes. Sur la plupart des cartes mères grand public, deux cartes fonctionnent en x8/x8, ce qui est normal.

## Mettre à jour les outils d'IA-Station

Les nouvelles versions d'IA-Station (console, alertes, webhooks, réglages...) s'installent sans réinstaller la machine : console, onglet « Mises à jour », carte « Outils d'IA-Station », bouton « Mettre à jour ». La dernière version publiée est téléchargée, chaque fichier est vérifié avant d'installer quoi que ce soit, et les outils actuels sont gardés de côté. Le modèle, vLLM, le pilote, Docker et les réglages ne sont pas touchés ; seuls le routeur local et la console redémarrent (quelques secondes, il faut se reconnecter). Le bouton « Revenir à la version précédente » annule la dernière mise à jour.

```bash
sudo ia-maj-systeme --outils
```
```bash
sudo ia-maj-systeme --outils-retour
```

Une machine installée avant cette fonction se met à niveau une fois à la main (remplacez `vAAAA.MM.JJ` par la dernière version publiée) :
```bash
curl -sL https://codeload.github.com/infoaicinformatique/aisystem/tar.gz/vAAAA.MM.JJ | tar xz -C /tmp && sudo bash /tmp/aisystem-*/install.sh --outils
```

## Mise à jour automatique de vLLM

Chaque nuit vers 4 h, la machine consulte la dernière version **stable** publiée sur GitHub. Elle ne l'installe que si :
- la version est parue depuis au moins 2 jours (réglable) ;
- aucune requête n'est en cours ;
- l'image Docker correspondante est publiée.

Elle redémarre alors vLLM sur la nouvelle version et pose une question test. Puis elle **contrôle** la nouvelle version : débit avec 1 flux et avec 8 en parallèle, et trois questions à réponse connue (calcul, connaissance, JSON). Les mêmes mesures sont prises sur l'ancienne version juste avant la bascule. La nouvelle version est refusée dans trois cas :

- elle ne charge pas le modèle ou rate la question test ;
- elle est plus lente de plus de 10 % (réglable) ;
- elle répond juste à moins de questions.

Elle revient alors à l'ancienne version, ne retentera plus celle-ci et envoie une alerte avec la raison (par exemple « 1 flux : 247 tokens/s contre 490 (-49 %) »). Pendant la bascule, de quelques minutes, `ia` passe par le cloud. Quand SGLang est le moteur en service, cette mise à jour attend qu'on revienne à vLLM.

SGLang se met à jour avec les autres composants (console, onglet « Mises à jour », ou `sudo ia-maj-systeme --sglang`) : dernière version stable, image CUDA 13, mêmes contrôles et retour arrière s'il est en service.

À la main :
```bash
sudo ia-maj-vllm --verifier
```
```bash
sudo ia-maj-vllm --forcer
```
```bash
sudo ia-maj-vllm --retour
```

## Commande `ia`

```bash
ia "explique-moi le fonctionnement d'un transformer"
cat contrat.txt | ia "résume ce document"
ia -c "question difficile"    # forcer Claude
ia -l "question"              # forcer le local
ia -v "question"              # afficher le routage, le juge et la vitesse
ia                            # conversation : /local /cloud /auto /nouveau /quitter
ia statut                     # cartes, vLLM, cloud
ia bench                      # vitesse : 1 requête, puis 16 en parallèle
```

**Le cloud prend le relais :**
- sur demande (`-c`) ;
- quand le texte est trop long pour le contexte local ;
- quand vLLM est indisponible (démarrage, mise à jour) ;
- quand la réponse locale est mauvaise.

Une réponse locale est jugée mauvaise si elle est vide, tronquée, tourne en boucle, change de langue, esquive la question, ou est mal notée par le juge. La clé API se règle dans la console, onglet « Routage & cloud ».
