#!/usr/bin/env python3
"""
Générateur des billets du Gala FS UEB.

Prend les 4 modèles PDF (4 billets par page A4) et produit :
  - sortie/billets_a_imprimer.pdf : toutes les planches prêtes pour l'imprimeur
  - sortie/billets.csv            : la liste des billets, à importer dans le serveur

Chaque billet reçoit :
  - un QR code unique dans le carré blanc (texte lisible par n'importe quel
    scanner : "QR SECURISE GALA FS UEB. SCAN LE 18 DEC." + un identifiant)
  - un numéro + un code de secours sous le QR
  - le même numéro sur la souche

Usage :
  python generer_billets.py            # génère selon QUANTITES ci-dessous
  python generer_billets.py --apercu   # 1 planche par type, filigrane APERCU
  python generer_billets.py --force    # écrase des billets déjà générés (DANGER)
"""
import argparse
import base64
import csv
import hashlib
import hmac
import os
import secrets
import sys

import pymupdf as fitz
import qrcode

ICI = os.path.dirname(os.path.abspath(__file__))
SORTIE = os.path.join(ICI, "sortie")
MODELES = os.path.join(ICI, "modeles")
FICHIER_CLE = os.path.join(ICI, "secret.key")

# ---------------------------------------------------------------- RÉGLAGES --
# Quantités : multiples de 4 (4 billets par planche). Total conseillé : 300.
QUANTITES = {
    "SIMPLE": 120,
    "VIP": 80,
    "COUPLE": 80,
    "PREMIUM": 20,
}

TYPES = {
    #  type       modèle PDF             prix   couleur du numéro sur la souche
    "SIMPLE":  ("BILLET_SIMPLE.pdf",   2000,  (0, 0, 0)),
    "VIP":     ("BILLET_VIP.pdf",      5000,  (1, 1, 1)),
    "COUPLE":  ("BILLET_COUPLE.pdf",   7000,  (1, 1, 1)),
    "PREMIUM": ("BILLET_PREMIUM.pdf", 10000,  (1, 1, 1)),
}

# Texte affiché par un scanner ordinaire. Uniquement MAJUSCULES, chiffres,
# espace et  $ % * + - . / :   (le QR reste ainsi petit et facile à lire).
MESSAGE_QR = "QR SECURISE. SCAN AU GALA LE 18 DEC:"

# Positions mesurées sur les modèles (en points PDF, page A4 566.88 x 841.92)
CARRE_X0, CARRE_X1 = 11.5, 64.5          # carré blanc du QR
CARRES_Y0 = [141.0, 351.5, 562.0, 771.5]  # haut du carré, billet 1 à 4
COTE = 52.5
SOUCHE_X = 541                            # colonne du numéro sur la souche
# ---------------------------------------------------------------------------


def charger_cle():
    if not os.path.exists(FICHIER_CLE):
        with open(FICHIER_CLE, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(FICHIER_CLE, 0o600)
        print(f"Nouvelle clé secrète créée : {FICHIER_CLE} (à copier sur le serveur, à ne jamais partager)")
    return bytes.fromhex(open(FICHIER_CLE).read().strip())


def b32(b):
    return base64.b32encode(b).decode().rstrip("=")


def nouveau_billet(cle):
    jeton = b32(secrets.token_bytes(10))                                # 16 car., 80 bits aléatoires
    sceau = b32(hmac.new(cle, jeton.encode(), hashlib.sha256).digest()[:5])  # 8 car.
    return jeton, sceau


def dessiner_qr(page, texte, x0, y0, cote):
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=3)
    qr.add_data(texte)
    qr.make(fit=True)
    m = qr.get_matrix()
    n = len(m)
    t = cote / n
    sh = page.new_shape()
    for r, ligne in enumerate(m):
        c = 0
        while c < n:
            if ligne[c]:
                d = c
                while d < n and ligne[d]:
                    d += 1
                # léger chevauchement pour éviter les liserés blancs à l'impression
                sh.draw_rect(fitz.Rect(x0 + c * t, y0 + r * t, x0 + d * t + 0.05, y0 + (r + 1) * t + 0.05))
                c = d
            else:
                c += 1
    sh.finish(color=None, fill=(0, 0, 0), width=0)
    sh.commit()
    return qr.version


def code_secours(jeton):
    return f"{jeton[:4]}-{jeton[4:8]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apercu", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    os.makedirs(SORTIE, exist_ok=True)
    nom_pdf = "apercu_billets.pdf" if a.apercu else "billets_a_imprimer.pdf"
    nom_csv = "apercu_billets.csv" if a.apercu else "billets.csv"
    chemin_csv = os.path.join(SORTIE, nom_csv)
    if not a.apercu and os.path.exists(chemin_csv) and not a.force:
        sys.exit("Des billets existent déjà (sortie/billets.csv). Relancer avec --force "
                 "invalide TOUS les billets déjà imprimés.")

    quantites = {k: 4 for k in TYPES} if a.apercu else QUANTITES
    for k, q in quantites.items():
        if q % 4:
            sys.exit(f"La quantité {k}={q} doit être un multiple de 4.")

    cle = charger_cle()
    sortie = fitz.open()
    lignes = []
    numero = 0
    deja = set()

    for type_pass, quantite in quantites.items():
        fichier, prix, couleur = TYPES[type_pass]
        modele = fitz.open(os.path.join(MODELES, fichier))
        largeur, hauteur = modele[0].rect.width, modele[0].rect.height
        for _ in range(quantite // 4):
            page = sortie.new_page(width=largeur, height=hauteur)
            page.show_pdf_page(page.rect, modele, 0)
            for i in range(4):
                numero += 1
                jeton, sceau = nouveau_billet(cle)
                while jeton[:8] in deja:      # codes de secours tous différents
                    jeton, sceau = nouveau_billet(cle)
                deja.add(jeton[:8])
                y0 = CARRES_Y0[i]
                cx = (CARRE_X0 + CARRE_X1) / 2
                dessiner_qr(page, MESSAGE_QR + jeton + sceau, cx - COTE / 2, y0, COTE)

                # numéro + code de secours sous le QR
                bande = fitz.Rect(CARRE_X0, y0 + COTE + 1.5, CARRE_X0 + 72, y0 + COTE + 10.5)
                page.draw_rect(bande, color=None, fill=(1, 1, 1), radius=0.25)
                etiquette = f"N° {numero:03d}  ·  {code_secours(jeton)}"
                lg = fitz.get_text_length(etiquette, fontname="hebo", fontsize=6.2)
                page.insert_text(fitz.Point(bande.x0 + (bande.width - lg) / 2, bande.y1 - 2.6), etiquette,
                                 fontname="hebo", fontsize=6.2, color=(0, 0, 0))

                # numéro sur la souche (vertical)
                page.insert_text(fitz.Point(SOUCHE_X, y0 - 19), f"N° {numero:03d}",
                                 fontname="hebo", fontsize=13, color=couleur, rotate=90)

                lignes.append({"numero": numero, "type_pass": type_pass, "prix": prix,
                               "jeton": jeton, "sceau": sceau, "code_secours": code_secours(jeton)})
            if a.apercu:
                page.insert_text(fitz.Point(120, 520), "APERCU - NE PAS IMPRIMER", fontname="hebo",
                                 fontsize=34, color=(1, 0, 0), rotate=0, fill_opacity=0.45)

    sortie.save(os.path.join(SORTIE, nom_pdf), garbage=4, deflate=True)
    with open(chemin_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(lignes[0].keys()))
        w.writeheader()
        w.writerows(lignes)
    print(f"{numero} billets -> sortie/{nom_pdf} ({len(sortie)} planches A4) et sortie/{nom_csv}")


if __name__ == "__main__":
    main()
