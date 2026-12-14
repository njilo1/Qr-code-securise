# Billetterie sécurisée — Gala FS UEB (18 décembre)

Trois outils :

| Outil | Rôle | Où il tourne |
|---|---|---|
| `generer_billets.py` | Place un QR unique, un numéro et un code de secours sur chaque billet de vos modèles | Votre PC uniquement |
| `serveur/app.py` | Base des billets, API, tableau de bord `/admin` | Un hébergement **HTTPS** (obligatoire pour la caméra des téléphones) |
| Application `/` | Vente (scan + formulaire) et contrôle à l'entrée, marche sur tout téléphone sans installation | Navigateur des vendeurs et contrôleurs |

## 1. Installer

```bash
pip install -r requirements.txt
```

## 2. Générer les billets (sur votre PC)

1. Réglez les quantités en haut de `generer_billets.py` (`QUANTITES`, multiples de 4).
2. Vérifiez d'abord avec un aperçu : `python generer_billets.py --apercu` → `sortie/apercu_billets.pdf` (filigrane rouge).
3. Générez les vrais billets : `python generer_billets.py` → `sortie/billets_a_imprimer.pdf` + `sortie/billets.csv`.

Le premier lancement crée `secret.key`. **Ne le partagez jamais** et gardez-en une copie sur une clé USB :
sans lui, le serveur ne peut plus vérifier les billets. Relancer la génération avec `--force` crée de
nouveaux codes : tous les billets déjà imprimés deviennent faux.

Impression : A4, **taille réelle (100 %)**, pas « ajuster à la page ». Testez une planche et scannez-la avant
de lancer les 75 planches.

## 3. Installer le serveur

Copiez sur l'hébergement : le dossier `serveur/`, `secret.key` (à côté du dossier `serveur/`) et `sortie/billets.csv`.

```bash
cd serveur
python app.py init Neo 123456              # premier compte admin (choisissez un vrai PIN)
python app.py importer ../sortie/billets.csv
python app.py                              # lance le serveur sur le port 5000
```

Sur un hébergeur WSGI (PythonAnywhere, Render…), l'objet à servir est `app` dans `serveur/app.py`.
Variables possibles : `GALA_DB` (chemin de la base), `GALA_CLE` (chemin de `secret.key`),
`GALA_ENTETE_IP` (en-tête portant l'adresse du client derrière un hébergeur, `X-Real-IP` sur PythonAnywhere).

Ensuite, sur `https://votre-site/admin` : ajoutez les vendeurs (lot de numéros obligatoire, ex. 001 à 050) et les contrôleurs, chacun avec son PIN.

Un compte a un seul rôle : le vendeur vend, le contrôleur contrôle les entrées, l'admin ne voit que `/admin`.
Une personne qui vend puis contrôle a besoin de deux comptes, avec deux PIN différents.

## 4. Vendre (13–17 déc.)

1. Le vendeur ouvre le site sur son téléphone (« Ajouter à l'écran d'accueil » conseillé) et entre son PIN.
2. Il scanne le billet. Le numéro et le type sont reconnus, le prix est rempli automatiquement.
3. Il saisit nom, téléphone, paiement et valide : le billet devient **actif**.
4. Il envoie la confirmation WhatsApp ou SMS à l'acheteur et remplit la souche.

Une réduction de prix exige le PIN d'un admin. Un vendeur ne peut activer que les numéros de son lot.

## 5. Le soir du gala

- Les contrôleurs se connectent, choisissent leur porte et scannent. Écran **vert** = entrée, **rouge** = refus (déjà scanné, non activé, annulé, faux).
- QR abîmé : tapez le code de secours imprimé sous le QR (ex. `3SDH-NGJI`).
- Coupure réseau : l'application valide avec la liste téléchargée (bouton « Mettre à jour la liste », automatique toutes les 30 s) et synchronise au retour du réseau. Pendant une coupure, gardez **un seul téléphone par porte**.
- Panne totale : imprimez la **liste de secours** depuis `/admin` le 18 après-midi.

## 6. Bilan

`/admin` → « Export billets » et « Export journal » (CSV lisibles dans Excel) ; rapprochement par vendeur directement sur le tableau de bord.

## Sauvegarde de la base (sur le serveur)

Une copie est faite toutes les 4 heures dans `/var/backups/gala/` et gardée 30 jours.
Copie immédiate : `systemctl start gala-sauvegarde`.

Restaurer (les ventes faites après la copie sont perdues) :

```bash
systemctl stop gala
rm -f /var/lib/gala/gala.db-wal /var/lib/gala/gala.db-shm
install -o gala -g gala -m 600 /var/backups/gala/gala-AAAAMMJJ-HHMM.db /var/lib/gala/gala.db
systemctl start gala
```

## Sécurité, en bref

- PIN : après 5 essais faux depuis une même adresse, blocage de 15 minutes au plus. Les téléphones d'un même Wi-Fi partagent cette adresse.
- Suspendre un compte dans `/admin` coupe sa session à la requête suivante. Un téléphone hors ligne n'est coupé qu'au retour du réseau.
- QR = `QR SECURISE. SCAN AU GALA LE 18 DEC:` + identifiant aléatoire (80 bits) + sceau HMAC (clé dans `secret.key`). Un scanner ordinaire affiche seulement ce message.
- Faux billet : impossible sans `secret.key` ; un identifiant inventé n'existe pas dans la base.
- Copie : le premier scan passe le billet à « utilisé », toute copie est refusée.
- Billet volé avant la vente : non activé, donc refusé.
- La liste hors ligne des téléphones ne contient que des empreintes (SHA-256), pas les codes eux-mêmes.
